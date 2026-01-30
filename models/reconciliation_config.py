# models/automated_reconciliation_config.py

from odoo import models, fields, api
import xmlrpc.client
import logging
from datetime import datetime
import re
from odoo.exceptions import UserError
import time

_logger = logging.getLogger(__name__)


class AutomatedReconciliationConfig(models.Model):
    _name = 'automated.reconciliation.config'
    _description = 'Configuración para conciliación automática'

    name = fields.Char(string="Nombre de configuración", required=True)
    url = fields.Char(string="URL", required=True)
    db = fields.Char(string="Base de datos", required=True)
    username = fields.Char(string="Usuario", required=True)
    password = fields.Char(string="Contraseña", required=True)
    journal_filter = fields.Integer(string="Filtro de Diario (ID)", required=True)
    target_account_id = fields.Integer(string="Cuenta contable objetivo (ID)", required=True)

    target_date = fields.Date(string="Fecha de conciliación inicio", required=True)
    target_date_end = fields.Date(string="Fecha de conciliación fin", required=True)

    tolerance = fields.Float(string="Tolerancia", digits=(12, 4), required=True)

    account_credit_id = fields.Integer(
        string="Cuenta de haber (ID)",
        help="ID de la cuenta contable que tendrá el movimiento en el haber (ej: CT - Banco Credicoop)",
        required=True
    )
    account_debit_id = fields.Integer(
        string="Cuenta de debe (ID)",
        help="ID de la cuenta contable que tendrá el movimiento en el debe (ej: Banco Credicoop Cta. Cte.)",
        required=True
    )
    suspense_account_id = fields.Integer(
        string="Cuenta transitoria (ID)",
        help="ID de la cuenta transitoria que se debe reemplazar (ej: 725 para 'Cuenta transitoria'). "
             "Cuando el sistema detecte esta cuenta, la cambiará a la 'Cuenta de haber'.",
        default=725
    )

    payment_ref = fields.Boolean(
        string="Referencia",
        default=True)
    date = fields.Boolean(
        string="Fecha",
        default=True)
    amount = fields.Boolean(
        string="Monto",
        default=True)
    account = fields.Boolean(
        string="Cuenta",
        default=True)

    # Configuración avanzada
    max_retries = fields.Integer(
        string="Máximo de reintentos",
        default=5,
        help="Número máximo de reintentos cuando hay errores HTTP 429")
    base_backoff = fields.Integer(
        string="Tiempo base de espera (segundos)",
        default=2,
        help="Tiempo base de espera entre reintentos (se incrementa exponencialmente)")
    batch_size = fields.Integer(
        string="Tamaño de lote",
        default=100,
        help="Número de líneas a procesar por lote")
    api_timeout = fields.Integer(
        string="Timeout API (segundos)",
        default=120,
        help="Tiempo máximo de espera para operaciones remotas")
    
    # Sistema de colas
    use_queue_system = fields.Boolean(
        string="Usar sistema de colas",
        default=True,
        help="Si está activado, usa procesamiento asíncrono con colas. "
             "Si está desactivado, usa el método síncrono tradicional.")
    
    # Relación con checkpoints
    checkpoint_ids = fields.One2many(
        'automated.reconciliation.checkpoint',
        'config_id',
        string='Checkpoints')

    @api.constrains('payment_ref', 'date', 'amount', 'account')
    def _check_at_least_one_matching_criteria(self):
        """Validar que al menos un criterio de matching esté activo."""
        for record in self:
            if not any([record.payment_ref, record.date, record.amount, record.account]):
                raise UserError(
                    "Debe seleccionar al menos un criterio de matching: "
                    "Referencia, Fecha, Monto o Cuenta"
                )

    def action_execute_reconciliation(self):
        """Ejecuta el proceso de conciliación automática usando sistema de colas."""
        self.ensure_one()
        _logger.info(f"=== EJECUTANDO CONCILIACIÓN ===")
        _logger.info(f"Config ID: {self.id}")
        _logger.info(f"Config Name: {self.name}")
        _logger.info(f"URL: {self.url}")
        _logger.info(f"DB: {self.db}")
        _logger.info(f"Username: {self.username}")
        _logger.info(f"Journal: {self.journal_filter}")
        _logger.info(f"Target Account: {self.target_account_id}")
        return self._execute_with_queue_system()
    
    def action_debug_reconciled_lines(self):
        """
        BOTÓN DE DEBUG: Consulta todas las líneas conciliadas en el rango de fechas
        y muestra información detallada de cada reconciliación.
        Este método puede removerse fácilmente cuando ya no sea necesario.
        """
        self.ensure_one()
        
        try:
            # Autenticar en el Odoo remoto
            models, uid = self._authenticate(
                self.url,
                self.db,
                self.username,
                self.password
            )
            
            # IDs problemáticos que fueron conciliados manualmente
            problematic_ids = [851126, 851137, 851142, 851157, 851168, 851170, 
                             851185, 851189, 851190, 851196, 851208, 851222, 851248]
            
            _logger.info(f"DEBUG: Consultando {len(problematic_ids)} líneas problemáticas conciliadas manualmente")
            
            # Buscar SOLO los IDs problemáticos
            domain = [
                ("id", "in", problematic_ids)
            ]
            
            # Consultar líneas conciliadas con TODOS los campos
            reconciled_lines = models.execute_kw(
                self.db,
                uid,
                self.password,
                'account.bank.statement.line',
                'search_read',
                [domain],
                {'fields': [
                    'id', 'name', 'payment_ref', 'date', 'amount', 
                    'move_id', 'is_reconciled', 'partner_id', 'journal_id'
                ]}
            )
            
            if not reconciled_lines:
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': 'Sin líneas encontradas',
                        'message': f'No se encontraron las {len(problematic_ids)} líneas problemáticas en la base de datos',
                        'type': 'warning',
                        'sticky': False,
                    }
                }
            
            _logger.info(f"DEBUG: Encontradas {len(reconciled_lines)} de {len(problematic_ids)} líneas problemáticas")
            
            # Para cada línea, obtener detalles completos de la reconciliación
            detailed_info = []
            
            for bank_line in reconciled_lines:
                line_info = {
                    'bank_line_id': bank_line['id'],
                    'bank_line_name': bank_line.get('name', 'N/A'),
                    'payment_ref': bank_line.get('payment_ref', 'N/A'),
                    'date': bank_line['date'],
                    'amount': bank_line['amount'],
                    'partner': bank_line.get('partner_id', [False, 'N/A'])[1] if bank_line.get('partner_id') else 'N/A',
                    'journal': bank_line.get('journal_id', [False, 'N/A'])[1] if bank_line.get('journal_id') else 'N/A',
                    'move_lines': []
                }
                
                # Obtener el move_id asociado
                if bank_line.get('move_id'):
                    move_id = bank_line['move_id'][0]
                    
                    # Obtener TODAS las líneas del move (asiento contable del extracto)
                    move_lines = models.execute_kw(
                        self.db,
                        uid,
                        self.password,
                        'account.move.line',
                        'search_read',
                        [[('move_id', '=', move_id)]],
                        {'fields': [
                            'id', 'name', 'account_id', 'debit', 'credit', 
                            'partner_id', 'reconciled', 'full_reconcile_id',
                            'amount_residual', 'date', 'ref'
                        ]}
                    )
                    
                    for ml in move_lines:
                        ml_info = {
                            'line_id': ml['id'],
                            'line_name': ml.get('name', 'N/A'),
                            'account': ml.get('account_id', [False, 'N/A'])[1] if ml.get('account_id') else 'N/A',
                            'account_id': ml.get('account_id', [False])[0] if ml.get('account_id') else False,
                            'debit': ml.get('debit', 0.0),
                            'credit': ml.get('credit', 0.0),
                            'partner': ml.get('partner_id', [False, 'N/A'])[1] if ml.get('partner_id') else 'N/A',
                            'reconciled': ml.get('reconciled', False),
                            'full_reconcile_id': ml.get('full_reconcile_id', [False, 'N/A'])[1] if ml.get('full_reconcile_id') else 'N/A',
                            'amount_residual': ml.get('amount_residual', 0.0),
                            'ref': ml.get('ref', 'N/A')
                        }
                        line_info['move_lines'].append(ml_info)
                        
                        # Si tiene full_reconcile_id, obtener TODAS las líneas reconciliadas juntas
                        if ml.get('full_reconcile_id'):
                            full_rec_id = ml['full_reconcile_id'][0]
                            
                            # Obtener todas las líneas con el mismo full_reconcile_id
                            all_reconciled = models.execute_kw(
                                self.db,
                                uid,
                                self.password,
                                'account.move.line',
                                'search_read',
                                [[('full_reconcile_id', '=', full_rec_id)]],
                                {'fields': [
                                    'id', 'name', 'move_id', 'move_name', 
                                    'account_id', 'debit', 'credit', 'partner_id',
                                    'date', 'ref'
                                ]}
                            )
                            
                            ml_info['reconciled_with'] = []
                            for rec_line in all_reconciled:
                                if rec_line['id'] != ml['id']:  # No incluir la misma línea
                                    ml_info['reconciled_with'].append({
                                        'line_id': rec_line['id'],
                                        'move_name': rec_line.get('move_name', 'N/A'),
                                        'account': rec_line.get('account_id', [False, 'N/A'])[1] if rec_line.get('account_id') else 'N/A',
                                        'debit': rec_line.get('debit', 0.0),
                                        'credit': rec_line.get('credit', 0.0),
                                        'date': rec_line.get('date', 'N/A'),
                                        'ref': rec_line.get('ref', 'N/A')
                                    })
                
                detailed_info.append(line_info)
            
            # Formatear la información para mostrar
            message_lines = [f"=== LÍNEAS CONCILIADAS ({len(detailed_info)}) ===\n"]
            
            for idx, info in enumerate(detailed_info, 1):
                message_lines.append(f"\n--- Línea {idx} ---")
                message_lines.append(f"ID Extracto: {info['bank_line_id']}")
                message_lines.append(f"Nombre: {info['bank_line_name']}")
                message_lines.append(f"Ref. Pago: {info['payment_ref']}")
                message_lines.append(f"Fecha: {info['date']}")
                message_lines.append(f"Monto: ${info['amount']:,.2f}")
                message_lines.append(f"Partner: {info['partner']}")
                message_lines.append(f"Diario: {info['journal']}")
                
                if info['move_lines']:
                    message_lines.append(f"\nApuntes contables ({len(info['move_lines'])}):")
                    for ml in info['move_lines']:
                        message_lines.append(f"  • Línea {ml['line_id']}: {ml['line_name']}")
                        message_lines.append(f"    Cuenta: {ml['account']} (ID: {ml['account_id']})")
                        message_lines.append(f"    Debe: ${ml['debit']:,.2f} | Haber: ${ml['credit']:,.2f}")
                        message_lines.append(f"    Partner: {ml['partner']}")
                        message_lines.append(f"    Reconciliado: {ml['reconciled']}")
                        message_lines.append(f"    Full Reconcile: {ml['full_reconcile_id']}")
                        message_lines.append(f"    Residual: ${ml['amount_residual']:,.2f}")
                        
                        if ml.get('reconciled_with'):
                            message_lines.append(f"    Reconciliado con:")
                            for rec in ml['reconciled_with']:
                                message_lines.append(f"      → Línea {rec['line_id']}: {rec['move_name']}")
                                message_lines.append(f"        Cuenta: {rec['account']}")
                                message_lines.append(f"        Debe: ${rec['debit']:,.2f} | Haber: ${rec['credit']:,.2f}")
                                message_lines.append(f"        Fecha: {rec['date']} | Ref: {rec['ref']}")
            
            full_message = "\n".join(message_lines)
            
            # Logear la información completa
            _logger.info(f"DEBUG: Información detallada de reconciliaciones:\n{full_message}")
            
            # Crear una notificación con resumen
            summary = f"Encontradas {len(detailed_info)} líneas conciliadas.\nVer log del servidor para detalles completos."
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Debug: Líneas Conciliadas',
                    'message': summary,
                    'type': 'success',
                    'sticky': True,
                }
            }
            
        except Exception as e:
            _logger.error(f"DEBUG: Error consultando líneas conciliadas: {e}", exc_info=True)
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Error',
                    'message': f'Error consultando líneas conciliadas: {str(e)}',
                    'type': 'danger',
                    'sticky': True,
                }
            }

    def _authenticate(self, url, db, username, password):
        """
        Autentica en el sistema remoto y retorna el cliente XML-RPC.
        
        Args:
            url: URL del servidor Odoo remoto (debe incluir https:// si es necesario)
            db: Nombre de la base de datos
            username: Usuario para autenticación
            password: Contraseña
            
        Returns:
            tuple: (models, uid) - Cliente XML-RPC de models y user ID
        """
        # Transport personalizado con timeout
        class TimeoutTransport(xmlrpc.client.Transport):
            def __init__(self, timeout=120, use_https=False):
                super().__init__()
                self.timeout = timeout
                self._use_https = use_https
            
            def make_connection(self, host):
                if self._use_https:
                    # Para HTTPS
                    import http.client
                    conn = http.client.HTTPSConnection(host, timeout=self.timeout)
                else:
                    # Para HTTP
                    conn = super().make_connection(host)
                    if hasattr(conn, 'timeout'):
                        conn.timeout = self.timeout
                return conn
        
        # Detectar si la URL usa HTTPS
        use_https = url.lower().startswith('https://')
        
        # Autenticar con common
        transport_common = TimeoutTransport(timeout=self.api_timeout or 120, use_https=use_https)
        common = xmlrpc.client.ServerProxy(
            f'{url}/xmlrpc/2/common',
            transport=transport_common,
            allow_none=False
        )
        uid = common.authenticate(db, username, password, {})
        
        if not uid:
            raise UserError(f"Autenticación fallida para usuario {username}")
        
        # Crear cliente de models con timeout configurado
        transport_models = TimeoutTransport(timeout=self.api_timeout or 120, use_https=use_https)
        models = xmlrpc.client.ServerProxy(
            f'{url}/xmlrpc/2/object',
            transport=transport_models,
            allow_none=False
        )
        
        _logger.info(f"Autenticación exitosa. UID: {uid}")
        return models, uid

    def _run_script(self, url, db, username, password, journal_filter,
                    target_account_id, target_date, target_date_end, tolerance):
        """
        Ejecuta el script de conciliación automática.
        
        Args:
            url: URL del servidor Odoo remoto
            db: Nombre de la base de datos
            username: Usuario para autenticación
            password: Contraseña
            journal_filter: ID del diario a filtrar
            target_account_id: ID de la cuenta objetivo
            target_date: Fecha de inicio del rango
            target_date_end: Fecha de fin del rango
            tolerance: Tolerancia para coincidencia de montos
            
        Returns:
            dict: Diccionario con las líneas procesadas
        """
        # Autenticación
        models, uid = self._authenticate(url, db, username, password)
        
        # Cache para evitar múltiples consultas
        journal_cache = {}
        bank_account_cache = {}
        
        # Función API call con configuración del registro
        def api_call(model_name, func, args, kwargs=None):
            """
            Wrapper para execute_kw con manejo de HTTP 429 (Too Many Requests)
            y reintentos con backoff incremental.
            """
            kwargs = kwargs or {}
            max_retries = self.max_retries
            base_backoff = self.base_backoff

            attempt = 0
            while True:
                try:
                    return models.execute_kw(
                        db,
                        uid,
                        password,
                        model_name,
                        func,
                        args,
                        kwargs,
                    )

                except xmlrpc.client.ProtocolError as e:
                    # Rate limit (429) → reintentamos con backoff
                    if getattr(e, "errcode", None) == 429 and attempt < max_retries:
                        attempt += 1
                        delay = base_backoff * attempt
                        _logger.warning(
                            "HTTP 429 en conciliación automática "
                            "(modelo %s, método %s). Reintento %s/%s en %ss",
                            model_name,
                            func,
                            attempt,
                            max_retries,
                            delay,
                        )
                        time.sleep(delay)
                        continue

                    # Si agotamos reintentos o es otro error HTTP, relanzamos
                    raise

                except Exception:
                    # Otros errores se relanzan tal cual
                    raise

        def extract_numeric_ref(ref_value):
            if not ref_value:
                return ref_value
            ref_value = ref_value.strip()
            match = re.search(r'\d+', ref_value)
            return match.group(0) if match else ref_value

        domain = [
            "&", "&", "&",
            ["journal_id", "=", journal_filter],
            ["is_reconciled", "=", False],
            ["move_id", "!=", False],
            ["date", ">=", target_date],
            ["date", "<=", target_date_end],
        ]

        bank_lines = api_call('account.bank.statement.line', 'search_read', [domain], {
            'fields': ['id', 'payment_ref', 'date', 'amount', 'move_id', 'tag_ids']
        })

        lines = []
        total_lines = len(bank_lines)
        batch_size = self.batch_size or 100
        
        _logger.info(f"Procesando {total_lines} líneas en lotes de {batch_size}")

        # Procesar por lotes
        for batch_start in range(0, total_lines, batch_size):
            batch_end = min(batch_start + batch_size, total_lines)
            batch_lines = bank_lines[batch_start:batch_end]
            
            # Actualizar progreso
            progress = (batch_start / total_lines) * 100 if total_lines > 0 else 0
            self.write({'processing_progress': progress})
            self.env.cr.commit()  # Commit para que el progreso sea visible
            
            _logger.info(f"Procesando lote {batch_start + 1}-{batch_end} de {total_lines} ({progress:.1f}%)")

            for line in batch_lines:
                diario_id = line['id']
                date_val = line['date']
                payment_ref_val = line['payment_ref']
                amount_val = line['amount']
                tag_ids = line.get('tag_ids', [])

                # Construir dominio basado en los checkboxes seleccionados
                domain_candidato = []
                
                # Cuenta: usar checkbox 'account'
                if self.account:
                    domain_candidato.append(("account_id", "=", target_account_id))
                
                # Fecha: usar checkbox 'date'
                if self.date:
                    domain_candidato.append(("date", "=", date_val))
                
                # Monto: usar checkbox 'amount'
                if self.amount:
                    domain_candidato.extend([
                        ("amount_residual", ">=", amount_val - tolerance),
                        ("amount_residual", "<=", amount_val + tolerance),
                    ])
                
                # Verificar si tiene la etiqueta "Transferencia Interna"
                es_transferencia_interna = False
                if tag_ids:
                    try:
                        # Obtener los nombres de las etiquetas
                        tags = api_call('account.bank.statement.line.tag', 'read', [tag_ids, ['name']])
                        tag_names = [tag['name'] for tag in tags if tag.get('name')]
                        es_transferencia_interna = any('Transferencia Interna' in name for name in tag_names)
                        
                        if es_transferencia_interna:
                            _logger.info(f"🏷️ Línea {diario_id}: Etiqueta 'Transferencia Interna' detectada. Tags: {tag_names}")
                    except Exception as e:
                        _logger.warning(f"Error al leer tags de línea {diario_id}: {str(e)}")
                
                # Referencia: usar checkbox 'payment_ref' EXCEPTO para transferencias internas
                numeric_ref = False
                
                if es_transferencia_interna:
                    # Para transferencias internas, NO usar referencia (no coinciden)
                    _logger.info(f"🔄 Transferencia Interna - NO usará referencia (búsqueda por fecha + monto + cuenta)")
                elif self.payment_ref:
                    # Solo si el checkbox está activo y NO es transferencia interna
                    numeric_ref = extract_numeric_ref(payment_ref_val)
                    if numeric_ref:
                        domain_candidato.append(("ref", "=", numeric_ref))

                # DEBUG: Log del dominio de búsqueda
                _logger.info(f"🔍 Línea {diario_id} | Payment Ref: '{payment_ref_val}' | "
                           f"Numeric Ref: '{numeric_ref}' | Es Transf. Interna: {es_transferencia_interna} | Monto: {amount_val}")
                _logger.info(f"🔍 Dominio de búsqueda: {domain_candidato}")

                # Buscar solo IDs con filtro de amount_residual incluido en el dominio
                candidato_ids = api_call('account.move.line', 'search', [domain_candidato])
                
                _logger.info(f"🔍 Candidatos encontrados: {len(candidato_ids)} IDs: {candidato_ids[:5] if candidato_ids else []}")
                
                matching = [{'id': cid, 'account_id': [target_account_id]} for cid in candidato_ids]

                conciliado = False
                mensaje = f"Línea {diario_id} NO reconciliada."
                date = datetime.strptime(date_val, '%Y-%m-%d').date()
                formatted_date = date.strftime('%d/%m/%Y')

                if len(matching) == 1:
                    # Ignorar errores de serialización - si concilia bien en remoto, marcar como éxito
                    conciliado_antes = False
                    conciliado_despues = False
                    
                    try:
                        move_line_to_reconcile = matching[0]['id']
                        target_account = target_account_id
                        
                        # Obtener el partner_id del documento a conciliar
                        try:
                            linea_doc = api_call('account.move.line', 'search_read', [
                                [('id', '=', move_line_to_reconcile)]
                            ], {'fields': ['partner_id']})
                            target_partner = linea_doc[0]['partner_id'][0] if linea_doc and linea_doc[0].get('partner_id') else False
                        except:
                            target_partner = False
                        
                        if not line.get('move_id'):
                            raise Exception("Extracto sin move_id")
                        
                        move_id = line['move_id'][0]
                        
                        # Verificar estado ANTES de conciliar
                        try:
                            estado_antes = api_call('account.bank.statement.line', 'search_read', 
                                                  [[("id", "=", diario_id)]], 
                                                  {'fields': ['is_reconciled']})
                            conciliado_antes = estado_antes[0]['is_reconciled'] if estado_antes else False
                        except:
                            conciliado_antes = False
                        
                        # Si ya está conciliado, saltar
                        if conciliado_antes:
                            conciliado = True
                            mensaje = f"Línea {diario_id} ya estaba reconciliada."
                            _logger.info(mensaje)
                        else:
                            # Usar caché del journal para evitar consultas repetidas
                            if journal_filter not in journal_cache:
                                journal = api_call('account.journal', 'search_read', 
                                                 [[('id', '=', journal_filter)]], 
                                                 {'fields': ['default_account_id']})
                                
                                if not journal or not journal[0].get('default_account_id'):
                                    raise Exception("Journal sin cuenta bancaria")
                                
                                journal_cache[journal_filter] = journal[0]['default_account_id'][0]
                            
                            bank_account_id = journal_cache[journal_filter]
                            
                            # ENFOQUE BASADO EN CÓDIGO ORIGINAL
                            # 
                            # El código original funcionaba así:
                            # 1. Itera sobre las líneas del move
                            # 2. Si la línea tiene DEBIT > 0 → cambiar cuenta a account_debit_id
                            # 3. Si la línea tiene CREDIT > 0 → cambiar cuenta a account_credit_id
                            # 4. Luego reconciliar
                            #
                            # Nota: NO filtra por suspense_account_id porque ese campo no existe
                            
                            try:
                                # Obtener el apunte contable
                                apunte_contable = api_call('account.move', 'search_read', 
                                                          [[('id', '=', move_id)]],
                                                          {'fields': ['line_ids', 'state']})
                                
                                if not apunte_contable:
                                    raise Exception(f"No se encontró el move {move_id}")
                                
                                move_state = apunte_contable[0].get('state', 'draft')
                                lineas_move = apunte_contable[0]['line_ids']
                                
                                _logger.info(f"🔍 DIAGNÓSTICO move {move_id}:")
                                _logger.info(f"   Estado del move: {move_state}")
                                _logger.info(f"   account_debit_id (configurado): {self.account_debit_id}")
                                _logger.info(f"   account_credit_id (configurado): {self.account_credit_id}")
                                _logger.info(f"   Líneas del move: {lineas_move}")
                                
                                # Si el move está publicado, ponerlo en borrador
                                if move_state == 'posted':
                                    _logger.info(f"   Poniendo move en borrador...")
                                    api_call('account.move', 'button_draft', [[move_id]])
                                    _logger.info(f"   ✓ Move en borrador")
                                
                                # Procesar cada línea del move
                                linea_modificada = None
                                for linea_id in lineas_move:
                                    l_id = api_call('account.move.line', 'search_read', 
                                                   [[('id', '=', linea_id)]],
                                                   {'fields': ['id', 'debit', 'credit', 'account_id', 'name']})
                                    
                                    if not l_id:
                                        continue
                                    
                                    linea = l_id[0]
                                    cuenta_actual = linea['account_id'][0] if linea.get('account_id') else None
                                    
                                    _logger.info(f"   Línea {linea_id}: debit={linea['debit']}, credit={linea['credit']}, cuenta={cuenta_actual}")
                                    
                                    # Si tiene DEBIT > 0 y no es la cuenta del banco
                                    if linea['debit'] > 0 and cuenta_actual != bank_account_id:
                                        _logger.info(f"   → Línea con DEBIT, cambiando cuenta a {self.account_debit_id}")
                                        api_call('account.move.line', 'write', [[linea_id]], {
                                            'account_id': self.account_debit_id,
                                        })
                                        linea_modificada = linea_id
                                        _logger.info(f"   ✓ Cuenta cambiada")
                                        break
                                    
                                    # Si tiene CREDIT > 0 y no es la cuenta del banco
                                    elif linea['credit'] > 0 and cuenta_actual != bank_account_id:
                                        _logger.info(f"   → Línea con CREDIT, cambiando cuenta a {self.account_credit_id}")
                                        api_call('account.move.line', 'write', [[linea_id]], {
                                            'account_id': self.account_credit_id,
                                        })
                                        linea_modificada = linea_id
                                        _logger.info(f"   ✓ Cuenta cambiada")
                                        break
                                
                                # Volver a publicar el move
                                _logger.info(f"   Publicando move...")
                                api_call('account.move', 'action_post', [[move_id]])
                                _logger.info(f"   ✓ Move publicado")
                                
                                # Ahora reconciliar
                                if linea_modificada:
                                    _logger.info(f"Conciliando línea {linea_modificada} con {move_line_to_reconcile}")
                                    api_call('account.move.line', 'reconcile', [[linea_modificada, move_line_to_reconcile]])
                                    _logger.info(f"✓ Reconciliación exitosa")
                                    conciliado_correctamente = True
                                else:
                                    _logger.warning(f"⚠️ No se encontró línea para modificar")
                                    conciliado_correctamente = False
                                
                            except Exception as e:
                                _logger.error(f"Error al reconciliar extracto {diario_id}: {str(e)}")
                                conciliado_correctamente = False
                            
                            # NO INTENTAR marcar is_reconciled manualmente
                            # Odoo lo calcula automáticamente basado en amount_residual
                            # Si la reconciliación fue exitosa, is_reconciled será True automáticamente
                            
                            # VERIFICAR estado DESPUÉS de conciliar
                            try:
                                estado_despues = api_call('account.bank.statement.line', 'search_read', 
                                                        [[("id", "=", diario_id)]], 
                                                        {'fields': ['is_reconciled']})
                                conciliado_despues = estado_despues[0]['is_reconciled'] if estado_despues else False
                            except:
                                conciliado_despues = conciliado_correctamente
                            
                            conciliado = conciliado_despues
                            
                            # Si se reconcilió, obtener información de la conciliación
                            info_conciliacion = ""
                            if conciliado:
                                try:
                                    # Buscar las líneas del move_id para ver su full_reconcile_id
                                    lineas_conciliadas = api_call('account.move.line', 'search_read', [
                                        [('move_id', '=', move_id)]
                                    ], {'fields': ['id', 'account_id', 'debit', 'credit', 'full_reconcile_id']})
                                    
                                    # Verificar si todas tienen full_reconcile_id
                                    full_rec_ids = [l.get('full_reconcile_id') for l in lineas_conciliadas if l.get('full_reconcile_id')]
                                    
                                    if full_rec_ids:
                                        # Buscar todas las líneas con el mismo full_reconcile_id
                                        full_rec_id = full_rec_ids[0][0] if isinstance(full_rec_ids[0], (list, tuple)) else full_rec_ids[0]
                                        todas_lineas_reconcile = api_call('account.move.line', 'search_read', [
                                            [('full_reconcile_id', '=', full_rec_id)]
                                        ], {'fields': ['id', 'move_id', 'move_name', 'debit', 'credit']})
                                        
                                        # VERIFICAR: Que las líneas reconciliadas sean EXACTAMENTE las esperadas
                                        lineas_ids_reconciliadas = [l['id'] for l in todas_lineas_reconcile]
                                        num_lineas = len(lineas_ids_reconciliadas)
                                        
                                        # Verificar que move_line_to_reconcile esté en la reconciliación
                                        tiene_linea_correcta = move_line_to_reconcile in lineas_ids_reconciliadas
                                        
                                        # Obtener los move_id únicos involucrados
                                        moves_involucrados = list(set([l['move_id'][0] if l.get('move_id') else None for l in todas_lineas_reconcile]))
                                        moves_involucrados = [m for m in moves_involucrados if m is not None]
                                        num_moves = len(moves_involucrados)
                                        moves_names = list(set([l.get('move_name', 'N/A') for l in todas_lineas_reconcile]))
                                        
                                        # Lo normal es 2 líneas (1 del extracto + 1 del documento buscado)
                                        if num_lineas != 2:
                                            info_conciliacion = f" ⚠️ ALERTA: {num_lineas} líneas reconciliadas (esperadas 2). {num_moves} asientos: {', '.join(moves_names)}"
                                        elif not tiene_linea_correcta:
                                            info_conciliacion = f" ⚠️ ERROR: Reconcilió con línea INCORRECTA (ID esperado: {move_line_to_reconcile}). Asientos: {', '.join(moves_names)}"
                                        else:
                                            info_conciliacion = f" ✓ Conciliación correcta: {num_lineas} líneas, {num_moves} asientos. Refs: {', '.join(moves_names)}"
                                    else:
                                        info_conciliacion = " (sin full_reconcile_id)"
                                except Exception as e_info:
                                    info_conciliacion = f" (error obteniendo info: {str(e_info)[:50]})"
                            
                            mensaje = f"Línea {diario_id} {'reconciliada exitosamente' if conciliado else 'NO reconciliada'}.{info_conciliacion}"
                            _logger.info(mensaje)
                    
                    except Exception as e:
                        # Incluso si hay error, verificar el estado final
                        try:
                            estado_final = api_call('account.bank.statement.line', 'search_read', 
                                                  [[("id", "=", diario_id)]], 
                                                  {'fields': ['is_reconciled']})
                            conciliado = estado_final[0]['is_reconciled'] if estado_final else False
                            if conciliado:
                                mensaje = f"Línea {diario_id} reconciliada (verificado después de error)."
                                _logger.info(mensaje)
                            else:
                                _logger.error(f"Error al procesar línea {diario_id}: {str(e)}")
                                mensaje = f"Línea {diario_id} NO reconciliada: {str(e)}"
                        except:
                            _logger.error(f"Error al procesar línea {diario_id}: {str(e)}")
                            mensaje = f"Línea {diario_id} NO reconciliada: {str(e)}"
                            conciliado = False

                lines.append({
                    'payment_ref': payment_ref_val,
                    'encontrados': len(candidato_ids) if 'candidato_ids' in locals() else 0,
                    'coincidencias': len(matching),
                    'conciliado': conciliado,
                    'message': mensaje
                })

        return {'lines': lines}
    
    def _find_candidates(self, api_call, target_account_id, date_val, amount_val, tolerance, payment_ref_val):
        """
        Busca candidatos para conciliación basándose en los criterios configurados.
        
        Args:
            api_call: Función para llamadas a la API remota
            target_account_id: ID de la cuenta objetivo
            date_val: Fecha de la transacción
            amount_val: Monto de la transacción
            tolerance: Tolerancia en el monto
            payment_ref_val: Referencia de pago
            
        Returns:
            list: Lista de IDs de candidatos encontrados
        """
        def extract_numeric_ref(ref_value):
            if not ref_value:
                return ref_value
            ref_value = ref_value.strip()
            match = re.search(r'\d+', ref_value)
            return match.group(0) if match else ref_value
        
        domain_candidato = [
            ("account_id", "=", target_account_id),
            ("date", "=", date_val),
            ("amount_residual", ">=", amount_val - tolerance),
            ("amount_residual", "<=", amount_val + tolerance),
        ]
        
        numeric_ref = False
        if self.payment_ref:
            numeric_ref = extract_numeric_ref(payment_ref_val)
        if numeric_ref:
            domain_candidato.append(("ref", "=", numeric_ref))
        
        return api_call('account.move.line', 'search', [domain_candidato])
    
    def _get_partner_from_line(self, api_call, move_line_id):
        """
        Obtiene el partner_id de una línea contable.
        
        Args:
            api_call: Función para llamadas a la API remota
            move_line_id: ID de la línea contable
            
        Returns:
            int/False: ID del partner o False si no existe
        """
        try:
            linea_doc = api_call('account.move.line', 'search_read', [
                [('id', '=', move_line_id)]
            ], {'fields': ['partner_id']})
            return linea_doc[0]['partner_id'][0] if linea_doc and linea_doc[0].get('partner_id') else False
        except:
            return False
    
    def _verify_reconciliation_state(self, api_call, line_id):
        """
        Verifica el estado de conciliación de una línea bancaria.
        
        Args:
            api_call: Función para llamadas a la API remota
            line_id: ID de la línea bancaria
            
        Returns:
            bool: True si está conciliada, False en caso contrario
        """
        try:
            estado = api_call('account.bank.statement.line', 'search_read', 
                            [[("id", "=", line_id)]], 
                            {'fields': ['is_reconciled']})
            return estado[0]['is_reconciled'] if estado else False
        except:
            return False
    
    def _get_bank_account_from_journal(self, api_call, journal_id, journal_cache):
        """
        Obtiene la cuenta bancaria asociada a un diario (con caché).
        
        Args:
            api_call: Función para llamadas a la API remota
            journal_id: ID del diario
            journal_cache: Diccionario de caché
            
        Returns:
            int: ID de la cuenta bancaria
        """
        if journal_id not in journal_cache:
            journal = api_call('account.journal', 'search_read', 
                             [[('id', '=', journal_id)]], 
                             {'fields': ['default_account_id']})
            
            if not journal or not journal[0].get('default_account_id'):
                raise Exception("Journal sin cuenta bancaria")
            
            journal_cache[journal_id] = journal[0]['default_account_id'][0]
        
        return journal_cache[journal_id]
    
    def _verify_reconciliation_details(self, api_call, move_id, move_line_to_reconcile):
        """
        Verifica los detalles de una conciliación.
        
        Args:
            api_call: Función para llamadas a la API remota
            move_id: ID del asiento contable
            move_line_to_reconcile: ID de la línea que debería estar conciliada
            
        Returns:
            str: Mensaje descriptivo de la verificación
        """
        try:
            lineas_conciliadas = api_call('account.move.line', 'search_read', [
                [('move_id', '=', move_id)]
            ], {'fields': ['id', 'account_id', 'debit', 'credit', 'full_reconcile_id']})
            
            full_rec_ids = [l.get('full_reconcile_id') for l in lineas_conciliadas if l.get('full_reconcile_id')]
            
            if not full_rec_ids:
                return " (sin full_reconcile_id)"
            
            full_rec_id = full_rec_ids[0][0] if isinstance(full_rec_ids[0], (list, tuple)) else full_rec_ids[0]
            todas_lineas_reconcile = api_call('account.move.line', 'search_read', [
                [('full_reconcile_id', '=', full_rec_id)]
            ], {'fields': ['id', 'move_id', 'move_name', 'debit', 'credit']})
            
            lineas_ids_reconciliadas = [l['id'] for l in todas_lineas_reconcile]
            num_lineas = len(lineas_ids_reconciliadas)
            tiene_linea_correcta = move_line_to_reconcile in lineas_ids_reconciliadas
            
            moves_involucrados = list(set([l['move_id'][0] if l.get('move_id') else None for l in todas_lineas_reconcile]))
            moves_involucrados = [m for m in moves_involucrados if m is not None]
            num_moves = len(moves_involucrados)
            moves_names = list(set([l.get('move_name', 'N/A') for l in todas_lineas_reconcile]))
            
            if num_lineas != 2:
                return f" ⚠️ ALERTA: {num_lineas} líneas reconciliadas (esperadas 2). {num_moves} asientos: {', '.join(moves_names)}"
            elif not tiene_linea_correcta:
                return f" ⚠️ ERROR: Reconcilió con línea INCORRECTA (ID esperado: {move_line_to_reconcile}). Asientos: {', '.join(moves_names)}"
            else:
                return f" ✓ Conciliación correcta: {num_lineas} líneas, {num_moves} asientos. Refs: {', '.join(moves_names)}"
                
        except Exception as e:
            return f" (error obteniendo info: {str(e)[:50]})"
    
    def _execute_with_queue_system(self):
        """
        Ejecuta la conciliación usando el sistema de colas asíncrono.
        Consulta líneas del Odoo REMOTO y crea el checkpoint con la cola.
        
        Returns:
            dict: Acción para abrir el dashboard del checkpoint creado
        """
        self.ensure_one()
        
        # Refrescar el registro desde la BD para asegurar valores actuales
        self.refresh()
        
        _logger.info(f"=== INICIANDO SISTEMA DE COLAS ===")
        _logger.info(f"Config tras refresh - ID: {self.id}, Name: {self.name}")
        _logger.info(f"URL: {self.url}, DB: {self.db}, Journal: {self.journal_filter}")
        
        try:
            # Autenticar en el Odoo remoto
            models, uid = self._authenticate(
                self.url,
                self.db,
                self.username,
                self.password
            )
            
            _logger.info(f"Consultando líneas bancarias en Odoo remoto...")
            
            # Buscar líneas en el Odoo REMOTO (no local)
            domain = [
                "&", "&", "&",
                ["journal_id", "=", self.journal_filter],
                ["is_reconciled", "=", False],
                ["move_id", "!=", False],
                ["date", ">=", self.target_date.strftime('%Y-%m-%d')],
                ["date", "<=", self.target_date_end.strftime('%Y-%m-%d')],
            ]
            
            # Consultar líneas remotas con campos necesarios
            remote_bank_lines = models.execute_kw(
                self.db,
                uid,
                self.password,
                'account.bank.statement.line',
                'search_read',
                [domain],
                {'fields': ['id', 'payment_ref', 'date', 'amount', 'move_id']}
            )
            
            if not remote_bank_lines:
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': 'Sin líneas para procesar',
                        'message': f'No se encontraron líneas bancarias pendientes en el rango de fechas especificado (consultado Odoo remoto).',
                        'type': 'warning',
                        'sticky': False,
                    }
                }
            
            _logger.info(f"Encontradas {len(remote_bank_lines)} líneas en Odoo remoto")
            
            # Crear el checkpoint
            batch_id = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
            checkpoint = self.env['automated.reconciliation.checkpoint'].create({
                'batch_id': batch_id,
                'config_id': self.id,
                'state': 'running',
                'total_lines': len(remote_bank_lines),
            })
            
            _logger.info(f"Creado checkpoint {batch_id} con {len(remote_bank_lines)} líneas")
            
            # Obtener moneda por defecto de la compañía
            default_currency = self.env.company.currency_id
            
            # Crear las líneas de cola con información remota
            queue_lines = []
            for remote_line in remote_bank_lines:
                # Parsear fecha string a objeto date
                line_date = fields.Date.from_string(remote_line['date'])
                
                queue_lines.append({
                    'checkpoint_id': checkpoint.id,
                    'remote_statement_line_id': remote_line['id'],  # ID de la línea REMOTA
                    'payment_ref': remote_line.get('payment_ref', ''),
                    'date': line_date,
                    'amount': remote_line['amount'],
                    'currency_id': default_currency.id,
                    'state': 'pending',
                    'scheduled_date': fields.Datetime.now(),
                    'priority': 'normal',
                })
            
            self.env['automated.reconciliation.queue.line'].create(queue_lines)
            
            _logger.info(f"Creadas {len(queue_lines)} líneas de cola para checkpoint {batch_id}")
            _logger.info(f"El procesamiento se realizará automáticamente por el cron cada 2 minutos")
            
            # Abrir el dashboard del checkpoint
            return {
                'type': 'ir.actions.act_window',
                'name': f'Progreso de Conciliación - {batch_id}',
                'res_model': 'automated.reconciliation.checkpoint',
                'res_id': checkpoint.id,
                'view_mode': 'form',
                'target': 'current',
            }
            
        except Exception as e:
            _logger.error(f"Error creando cola de conciliación: {e}", exc_info=True)
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Error',
                    'message': f'Error al crear la cola: {str(e)}',
                    'type': 'danger',
                    'sticky': True,
                }
            }