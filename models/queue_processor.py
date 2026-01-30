# -*- coding: utf-8 -*-

from odoo import models, fields, api
from datetime import datetime, timedelta
import logging
import time
import re
import xmlrpc.client
from .flow_control import RateLimiter, CircuitBreaker, CircuitOpenError

_logger = logging.getLogger(__name__)

# Instancias globales de RateLimiter y CircuitBreaker
RATE_LIMITER = RateLimiter(max_requests=5, time_window=1.0)  # 5 requests/segundo
CIRCUIT_BREAKER = CircuitBreaker(failure_threshold=10, timeout_duration=300)  # 10 fallos, 5min timeout


class AutomatedReconciliationQueueProcessor(models.Model):
    _name = 'automated.reconciliation.queue.processor'
    _description = 'Procesador de Cola de Conciliación'
    
    # Este modelo no tiene registros, solo métodos de procesamiento
    
    @api.model
    def process_queue_batch(self, checkpoint_id=None, batch_size=50):
        """
        Procesa un batch de líneas de cola pendientes.
        
        Args:
            checkpoint_id: ID del checkpoint a procesar (opcional)
            batch_size: Número de líneas a procesar en este batch
            
        Returns:
            dict: Estadísticas del procesamiento
        """
        checkpoint_obj = self.env['automated.reconciliation.checkpoint']
        queue_line_obj = self.env['automated.reconciliation.queue.line']
        
        # Si se especificó un checkpoint, procesar solo sus líneas
        if checkpoint_id:
            checkpoint = checkpoint_obj.browse(checkpoint_id)
            if not checkpoint.exists():
                _logger.error(f"Checkpoint {checkpoint_id} no existe")
                return {'error': 'Checkpoint no encontrado'}
            
            # Verificar que el checkpoint esté activo
            if checkpoint.state != 'running':
                _logger.info(f"Checkpoint {checkpoint.batch_id} no está en estado 'running' (actual: {checkpoint.state})")
                return {'skipped': True, 'reason': f"Estado: {checkpoint.state}"}
            
            # Obtener líneas pendientes de este checkpoint
            lines_to_process = queue_line_obj.search([
                ('checkpoint_id', '=', checkpoint_id),
                ('state', '=', 'pending'),
                ('scheduled_date', '<=', fields.Datetime.now()),
            ], limit=batch_size, order='priority desc, scheduled_date asc, id asc')
        else:
            # Procesar líneas de cualquier checkpoint activo
            lines_to_process = queue_line_obj.get_lines_to_process(batch_size=batch_size)
        
        if not lines_to_process:
            _logger.info("No hay líneas pendientes para procesar")
            return {'processed': 0, 'message': 'No hay líneas pendientes'}
        
        _logger.info(f"Procesando batch de {len(lines_to_process)} líneas")
        
        # Estadísticas del batch
        stats = {
            'processed': 0,
            'success': 0,
            'failed': 0,
            'skipped': 0,
            'circuit_open': 0,
        }
        
        # Procesar cada línea
        for line in lines_to_process:
            try:
                # Verificar si el checkpoint sigue activo
                if line.checkpoint_id.state != 'running':
                    _logger.info(f"Checkpoint {line.checkpoint_id.batch_id} pausado/detenido, finalizando batch")
                    break
                
                # Procesar la línea con rate limiting y circuit breaker
                result = self._process_single_line(line)
                
                # Actualizar estadísticas
                stats['processed'] += 1
                if result['status'] == 'success':
                    stats['success'] += 1
                elif result['status'] == 'failed':
                    stats['failed'] += 1
                elif result['status'] == 'skipped':
                    stats['skipped'] += 1
                
            except CircuitOpenError as e:
                # El circuit breaker está abierto, detener procesamiento
                _logger.warning(f"Circuit breaker abierto: {e}. Deteniendo batch.")
                stats['circuit_open'] += 1
                break
            except Exception as e:
                _logger.error(f"Error inesperado procesando línea {line.id}: {e}", exc_info=True)
                stats['failed'] += 1
                line.mark_as_failed(error_message=f"Error inesperado: {str(e)}")
        
        # Actualizar progreso del checkpoint
        if lines_to_process and lines_to_process[0].checkpoint_id:
            checkpoint = lines_to_process[0].checkpoint_id
            checkpoint.update_progress(
                success=stats['success'],
                failed=stats['failed'],
                skipped=stats['skipped']
            )
            
            # Si ya se procesaron todas las líneas, marcar checkpoint como completado
            if checkpoint.processed_lines >= checkpoint.total_lines:
                checkpoint.mark_completed()
        
        _logger.info(
            f"Batch completado: {stats['processed']} líneas - "
            f"✅ {stats['success']} | ❌ {stats['failed']} | ⏭️ {stats['skipped']}"
        )
        
        return stats
    
    def _process_single_line(self, line):
        """
        Procesa una única línea de cola.
        
        Args:
            line: Recordset de automated.reconciliation.queue.line
            
        Returns:
            dict: Resultado del procesamiento {'status': 'success'|'failed'|'skipped', ...}
        """
        start_time = time.time()
        
        try:
            # Marcar como procesando
            line.mark_as_processing()
            
            # Obtener la configuración
            config = line.config_id
            
            # Aplicar rate limiting
            with RATE_LIMITER:
                # Aplicar circuit breaker
                with CIRCUIT_BREAKER:
                    # Autenticar en Odoo remoto
                    models, uid = config._authenticate(
                        config.url,
                        config.db,
                        config.username,
                        config.password
                    )
                    
                    # API call wrapper con retry logic
                    def api_call(model_name, func, args, kwargs=None):
                        kwargs = kwargs or {}
                        max_retries = config.max_retries
                        base_backoff = config.base_backoff
                        
                        attempt = 0
                        while True:
                            try:
                                return models.execute_kw(
                                    config.db,
                                    uid,
                                    config.password,
                                    model_name,
                                    func,
                                    args,
                                    kwargs,
                                )
                            except xmlrpc.client.ProtocolError as e:
                                if getattr(e, "errcode", None) == 429 and attempt < max_retries:
                                    attempt += 1
                                    delay = base_backoff * attempt
                                    _logger.warning(
                                        f"HTTP 429 procesando línea {line.id}. "
                                        f"Reintento {attempt}/{max_retries} en {delay}s"
                                    )
                                    time.sleep(delay)
                                    continue
                                raise
                            except Exception:
                                raise
                    
                    # Buscar candidatos en Odoo remoto usando los datos de la línea
                    def extract_numeric_ref(ref_value):
                        if not ref_value:
                            return ref_value
                        ref_value = ref_value.strip()
                        match = re.search(r'\d+', ref_value)
                        return match.group(0) if match else ref_value
                    
                    # Construir dominio de búsqueda
                    domain_candidato = [
                        ("account_id", "=", config.target_account_id),
                        ("date", "=", line.date.strftime('%Y-%m-%d')),
                        ("amount_residual", ">=", line.amount - config.tolerance),
                        ("amount_residual", "<=", line.amount + config.tolerance),
                    ]
                    
                    # Agregar filtro por payment_ref si está configurado
                    if config.payment_ref and line.payment_ref:
                        numeric_ref = extract_numeric_ref(line.payment_ref)
                        if numeric_ref:
                            domain_candidato.append(("ref", "=", numeric_ref))
                    
                    # Buscar candidatos
                    candidato_ids = api_call('account.move.line', 'search', [domain_candidato])
                    
                    if not candidato_ids:
                        # No se encontraron candidatos
                        processing_time = time.time() - start_time
                        line.mark_as_skipped(reason='No se encontraron candidatos para conciliar')
                        return {'status': 'skipped', 'processing_time': processing_time}
                    
                    if len(candidato_ids) > 1:
                        # Múltiples candidatos encontrados
                        processing_time = time.time() - start_time
                        line.mark_as_skipped(
                            reason=f'Se encontraron {len(candidato_ids)} candidatos (se esperaba 1)'
                        )
                        return {'status': 'skipped', 'processing_time': processing_time}
                    
                    # Hay exactamente 1 candidato, proceder con la conciliación
                    move_line_to_reconcile = candidato_ids[0]
                    
                    # Ejecutar la conciliación en el Odoo remoto usando el mismo flujo que el código original
                    try:
                        # 1. Obtener información del extracto bancario (move_id)
                        statement_line_data = api_call('account.bank.statement.line', 'search_read', 
                                                       [[('id', '=', line.remote_statement_line_id)]], 
                                                       {'fields': ['move_id']})
                        
                        if not statement_line_data or not statement_line_data[0].get('move_id'):
                            raise Exception("No se pudo obtener el move_id del extracto")
                        
                        move_id = statement_line_data[0]['move_id'][0]
                        
                        # 2. Obtener las líneas del move y su estado
                        move_data = api_call('account.move', 'search_read', 
                                            [[('id', '=', move_id)]],
                                            {'fields': ['line_ids', 'state']})
                        
                        if not move_data:
                            raise Exception(f"No se encontró el move {move_id}")
                        
                        move_state = move_data[0].get('state', 'draft')
                        lineas_move = move_data[0]['line_ids']
                        
                        # 3. Obtener la cuenta del banco desde el journal
                        journal_data = api_call('account.journal', 'search_read',
                                               [[('id', '=', config.journal_filter)]],
                                               {'fields': ['default_account_id']})
                        
                        bank_account_id = journal_data[0]['default_account_id'][0] if journal_data and journal_data[0].get('default_account_id') else None
                        
                        suspense_account_id = config.suspense_account_id or 725  # Default: cuenta transitoria
                        
                        _logger.info(f"🔍 DIAGNÓSTICO move {move_id}:")
                        _logger.info(f"   Estado del move: {move_state}")
                        _logger.info(f"   suspense_account_id (transitoria): {suspense_account_id}")
                        _logger.info(f"   account_credit_id (destino CT): {config.account_credit_id}")
                        _logger.info(f"   bank_account_id: {bank_account_id}")
                        _logger.info(f"   Líneas del move: {lineas_move}")
                        
                        # 4. Si el move está publicado, ponerlo en borrador
                        if move_state == 'posted':
                            _logger.info(f"   Poniendo move en borrador...")
                            try:
                                api_call('account.move', 'button_draft', [[move_id]])
                            except Exception as draft_err:
                                if "cannot marshal None" in str(draft_err):
                                    pass  # El método funcionó pero retornó None
                                else:
                                    raise draft_err
                            _logger.info(f"   ✓ Move en borrador")
                        
                        # 5. Procesar cada línea del move
                        linea_modificada = None
                        linea_ya_en_ct = None  # Para casos donde ya se cambió antes
                        
                        for linea_id in lineas_move:
                            l_data = api_call('account.move.line', 'search_read', 
                                             [[('id', '=', linea_id)]],
                                             {'fields': ['id', 'debit', 'credit', 'account_id', 'name']})
                            
                            if not l_data:
                                continue
                            
                            linea = l_data[0]
                            cuenta_actual = linea['account_id'][0] if linea.get('account_id') else None
                            
                            _logger.info(f"   Línea {linea_id}: debit={linea['debit']}, credit={linea['credit']}, cuenta={cuenta_actual}")
                            
                            # LÓGICA CORREGIDA:
                            # Si la línea está en la cuenta TRANSITORIA → cambiar a account_credit_id (CT)
                            if cuenta_actual == suspense_account_id:
                                _logger.info(f"   → Línea en CUENTA TRANSITORIA ({suspense_account_id}), cambiando a CT ({config.account_credit_id})")
                                api_call('account.move.line', 'write', [[linea_id], {
                                    'account_id': config.account_credit_id,
                                }])
                                linea_modificada = linea_id
                                _logger.info(f"   ✓ Cuenta cambiada de {suspense_account_id} a {config.account_credit_id}")
                                break
                            # Si la línea YA está en la cuenta CT (fue modificada antes pero no reconciliada)
                            elif cuenta_actual == config.account_credit_id:
                                _logger.info(f"   → Línea YA está en CT ({config.account_credit_id}), no necesita cambio")
                                linea_ya_en_ct = linea_id
                        
                        # Si no encontramos línea transitoria pero sí una ya en CT, usarla
                        if not linea_modificada and linea_ya_en_ct:
                            linea_modificada = linea_ya_en_ct
                            _logger.info(f"   Usando línea existente en CT: {linea_modificada}")
                        
                        # 6. Volver a publicar el move (solo si estaba en draft o se modificó)
                        if move_state == 'draft' or linea_modificada != linea_ya_en_ct:
                            _logger.info(f"   Publicando move...")
                            try:
                                api_call('account.move', 'action_post', [[move_id]])
                            except Exception as post_err:
                                if "cannot marshal None" in str(post_err):
                                    pass  # El método funcionó pero retornó None
                                else:
                                    raise post_err
                            _logger.info(f"   ✓ Move publicado")
                        
                        # 7. Reconciliar las líneas
                        if linea_modificada:
                            _logger.info(f"Conciliando línea {linea_modificada} con {move_line_to_reconcile}")
                            try:
                                api_call('account.move.line', 'reconcile', [[linea_modificada, move_line_to_reconcile]])
                                _logger.info(f"✓ Reconciliación exitosa")
                            except Exception as reconcile_err:
                                # El método reconcile retorna None, lo cual causa error en XML-RPC
                                # pero la reconciliación SÍ se ejecutó correctamente
                                if "cannot marshal None" in str(reconcile_err):
                                    _logger.info(f"✓ Reconciliación exitosa (ignorando error de serialización XML-RPC)")
                                else:
                                    raise reconcile_err
                            conciliado = True
                        else:
                            _logger.warning(f"⚠️ No se encontró línea para modificar en move {move_id}")
                            conciliado = False
                        
                        if not conciliado:
                            raise Exception("No se pudo modificar ninguna línea del move")
                        
                        # Conciliación exitosa
                        processing_time = time.time() - start_time
                        line.mark_as_done(
                            remote_move_line_id=move_line_to_reconcile,
                            processing_time=processing_time
                        )
                        
                        _logger.info(
                            f"✓ Línea {line.remote_statement_line_id} conciliada exitosamente "
                            f"con move_line {move_line_to_reconcile} (is_reconciled={conciliado})"
                        )
                        
                        return {
                            'status': 'success',
                            'processing_time': processing_time,
                            'remote_move_line_id': move_line_to_reconcile
                        }
                        
                    except Exception as reconcile_error:
                        # Error durante la conciliación
                        processing_time = time.time() - start_time
                        error_msg = f"Error en conciliación: {str(reconcile_error)}"
                        line.mark_as_failed(error_message=error_msg, processing_time=processing_time)
                        return {'status': 'failed', 'processing_time': processing_time}
        
        except CircuitOpenError:
            # Propagar el error para que el batch lo maneje
            raise
        
        except Exception as e:
            # Error durante el procesamiento
            processing_time = time.time() - start_time
            error_message = str(e)
            _logger.error(f"Error procesando línea {line.id}: {error_message}", exc_info=True)
            line.mark_as_failed(error_message=error_message, processing_time=processing_time)
            return {'status': 'failed', 'error': error_message, 'processing_time': processing_time}
    
    @api.model
    def process_all_active_checkpoints(self, batch_size=50):
        """
        Procesa un batch de líneas para todos los checkpoints activos.
        
        Este método es llamado por el cron job.
        
        Args:
            batch_size: Número total de líneas a procesar en esta ejecución
            
        Returns:
            dict: Estadísticas del procesamiento
        """
        checkpoint_obj = self.env['automated.reconciliation.checkpoint']
        
        # Obtener todos los checkpoints activos
        active_checkpoints = checkpoint_obj.get_active_checkpoints()
        
        if not active_checkpoints:
            _logger.info("No hay checkpoints activos para procesar")
            return {'message': 'No hay checkpoints activos'}
        
        _logger.info(f"Procesando {len(active_checkpoints)} checkpoints activos")
        
        # Distribuir el batch_size entre los checkpoints activos
        lines_per_checkpoint = max(1, batch_size // len(active_checkpoints))
        
        total_stats = {
            'checkpoints_processed': 0,
            'total_lines': 0,
            'success': 0,
            'failed': 0,
            'skipped': 0,
            'circuit_open': 0,
        }
        
        # Procesar cada checkpoint
        for checkpoint in active_checkpoints:
            try:
                stats = self.process_queue_batch(
                    checkpoint_id=checkpoint.id,
                    batch_size=lines_per_checkpoint
                )
                
                if 'processed' in stats:
                    total_stats['checkpoints_processed'] += 1
                    total_stats['total_lines'] += stats.get('processed', 0)
                    total_stats['success'] += stats.get('success', 0)
                    total_stats['failed'] += stats.get('failed', 0)
                    total_stats['skipped'] += stats.get('skipped', 0)
                    total_stats['circuit_open'] += stats.get('circuit_open', 0)
                
                # Si el circuit breaker se abrió, detener procesamiento
                if stats.get('circuit_open', 0) > 0:
                    _logger.warning("Circuit breaker abierto, deteniendo procesamiento de checkpoints")
                    break
                    
            except Exception as e:
                _logger.error(f"Error procesando checkpoint {checkpoint.batch_id}: {e}", exc_info=True)
                checkpoint.mark_failed(error_message=str(e))
        
        _logger.info(
            f"Procesamiento completado: {total_stats['checkpoints_processed']} checkpoints, "
            f"{total_stats['total_lines']} líneas - "
            f"✅ {total_stats['success']} | ❌ {total_stats['failed']} | ⏭️ {total_stats['skipped']}"
        )
        
        return total_stats
    
    @api.model
    def cron_process_queue(self):
        """
        Método llamado por el cron job para procesar la cola.
        
        Este método se ejecuta cada N minutos según la configuración del cron.
        """
        _logger.info("Cron: Iniciando procesamiento de cola")
        
        try:
            # Procesar hasta 50 líneas por ejecución del cron
            stats = self.process_all_active_checkpoints(batch_size=50)
            
            _logger.info(f"Cron: Procesamiento completado - {stats}")
            
        except Exception as e:
            _logger.error(f"Cron: Error durante procesamiento: {e}", exc_info=True)
