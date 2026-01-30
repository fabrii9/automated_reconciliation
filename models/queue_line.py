# -*- coding: utf-8 -*-

from odoo import models, fields, api
from datetime import datetime, timedelta
import logging

_logger = logging.getLogger(__name__)


class AutomatedReconciliationQueueLine(models.Model):
    _name = 'automated.reconciliation.queue.line'
    _description = 'Línea de Cola de Conciliación'
    _order = 'priority desc, scheduled_date asc, id asc'
    
    # Referencia al checkpoint
    checkpoint_id = fields.Many2one(
        'automated.reconciliation.checkpoint',
        string='Checkpoint',
        required=True,
        ondelete='cascade',
        index=True
    )
    
    # Referencia a la configuración
    config_id = fields.Many2one(
        'automated.reconciliation.config',
        string='Configuración',
        related='checkpoint_id.config_id',
        store=True,
        index=True,
        readonly=True
    )
    
    # Identificador del batch
    batch_id = fields.Char(
        string='Batch ID',
        related='checkpoint_id.batch_id',
        store=True,
        index=True
    )
    
    # ID de la línea en el Odoo REMOTO
    remote_statement_line_id = fields.Integer(
        string='ID Línea Remota',
        required=True,
        help='ID de la línea de extracto bancario en el Odoo remoto',
        index=True
    )
    
    # Datos de la línea remota (almacenados directamente)
    payment_ref = fields.Char(string='Referencia de Pago')
    date = fields.Date(string='Fecha', required=True, index=True)
    amount = fields.Float(string='Monto', required=True)
    currency_id = fields.Many2one('res.currency', string='Moneda')
    
    # Estado de la línea
    state = fields.Selection([
        ('pending', 'Pendiente'),
        ('processing', 'Procesando'),
        ('done', 'Completado'),
        ('failed', 'Fallido'),
        ('skipped', 'Omitido')
    ], string='Estado', default='pending', required=True, index=True)
    
    # Control de reintentos
    attempts = fields.Integer(string='Intentos', default=0)
    max_attempts = fields.Integer(string='Máximo Intentos', default=5)
    scheduled_date = fields.Datetime(
        string='Programado para',
        default=fields.Datetime.now,
        help='Fecha y hora en la que se procesará/reintentará esta línea',
        index=True
    )
    
    # Prioridad
    priority = fields.Selection([
        ('low', 'Baja'),
        ('normal', 'Normal'),
        ('high', 'Alta')
    ], string='Prioridad', default='normal', index=True)
    
    # Resultado del procesamiento
    remote_move_line_id = fields.Integer(
        string='ID Movimiento Conciliado',
        help='ID de la línea de movimiento en Odoo remoto que fue conciliada'
    )
    
    partner_id = fields.Many2one(
        'res.partner',
        string='Contacto',
        help='Contacto asociado a la conciliación'
    )
    
    error_message = fields.Text(string='Mensaje de Error')
    
    # Métricas
    processing_time = fields.Float(
        string='Tiempo de Procesamiento (s)',
        help='Tiempo que tomó procesar esta línea en segundos'
    )
    
    processed_at = fields.Datetime(string='Procesado el')
    
    # Timestamps
    created_at = fields.Datetime(string='Creado el', default=fields.Datetime.now, readonly=True)
    updated_at = fields.Datetime(string='Actualizado el', readonly=True)
    
    @api.model_create_multi
    def create(self, vals_list):
        """Override para registrar created_at."""
        for vals in vals_list:
            vals['created_at'] = fields.Datetime.now()
            vals['updated_at'] = fields.Datetime.now()
        return super(AutomatedReconciliationQueueLine, self).create(vals_list)
    
    def write(self, vals):
        """Override para registrar updated_at."""
        vals['updated_at'] = fields.Datetime.now()
        return super(AutomatedReconciliationQueueLine, self).write(vals)
    
    def mark_as_processing(self):
        """Marca la línea como en procesamiento."""
        self.ensure_one()
        self.write({
            'state': 'processing',
            'attempts': self.attempts + 1,
        })
        _logger.info(f"Queue line {self.id}: Marcada como 'processing' (intento {self.attempts})")
    
    def mark_as_done(self, remote_move_line_id=None, partner_id=None, processing_time=0.0):
        """
        Marca la línea como completada exitosamente.
        
        Args:
            remote_move_line_id: ID de la línea de movimiento en Odoo 18
            partner_id: ID del contacto asociado
            processing_time: Tiempo de procesamiento en segundos
        """
        self.ensure_one()
        vals = {
            'state': 'done',
            'processed_at': fields.Datetime.now(),
            'processing_time': processing_time,
            'error_message': False,
        }
        if remote_move_line_id:
            vals['remote_move_line_id'] = remote_move_line_id
        if partner_id:
            vals['partner_id'] = partner_id
        
        self.write(vals)
        _logger.info(f"Queue line {self.id}: Marcada como 'done' (tiempo: {processing_time:.2f}s)")
    
    def mark_as_failed(self, error_message, processing_time=0.0):
        """
        Marca la línea como fallida y programa reintento si corresponde.
        
        Args:
            error_message: Descripción del error
            processing_time: Tiempo de procesamiento en segundos
        """
        self.ensure_one()
        
        vals = {
            'error_message': error_message,
            'processing_time': processing_time,
            'processed_at': fields.Datetime.now(),
        }
        
        # Si aún no alcanzó el máximo de intentos, programar reintento con backoff exponencial
        if self.attempts < self.max_attempts:
            # Backoff exponencial: 2^attempts minutos
            backoff_minutes = 2 ** self.attempts
            scheduled_date = datetime.now() + timedelta(minutes=backoff_minutes)
            vals['scheduled_date'] = scheduled_date
            vals['state'] = 'pending'
            _logger.warning(
                f"Queue line {self.id}: Fallo en intento {self.attempts}/{self.max_attempts}. "
                f"Reintentará en {backoff_minutes} minutos ({scheduled_date}). "
                f"Error: {error_message}"
            )
        else:
            # Ya se alcanzó el máximo de intentos, marcar como skipped
            vals['state'] = 'skipped'
            _logger.error(
                f"Queue line {self.id}: Alcanzó el máximo de intentos ({self.max_attempts}). "
                f"Marcada como 'skipped'. Error: {error_message}"
            )
        
        self.write(vals)
    
    def mark_as_skipped(self, reason='Sin coincidencias encontradas'):
        """
        Marca la(s) línea(s) como omitida(s) (sin procesar).
        
        Args:
            reason: Razón por la cual se omitió
        """
        self.write({
            'state': 'skipped',
            'error_message': reason,
            'processed_at': fields.Datetime.now(),
        })
        if len(self) == 1:
            _logger.info(f"Queue line {self.id}: Marcada como 'skipped'. Razón: {reason}")
        else:
            _logger.info(f"Queue lines ({len(self)} líneas): Marcadas como 'skipped'. Razón: {reason}")
    
    def action_retry(self):
        """
        Acción para reintentar manualmente una línea fallida.
        Disponible desde el botón en la vista de formulario.
        """
        for line in self:
            if line.state == 'failed':
                line.write({
                    'state': 'pending',
                    'scheduled_date': fields.Datetime.now(),
                    'error_message': False,
                    'attempts': 0,  # Resetear intentos
                })
                _logger.info(f"Queue line {line.id}: Reintento manual programado")
        
        return True
    
    def action_skip(self):
        """Acción para omitir manualmente una línea."""
        for line in self:
            if line.state in ('pending', 'failed'):
                line.mark_as_skipped(reason='Omitido manualmente por el usuario')
        
        return True
    
    @api.model
    def get_lines_to_process(self, batch_size=50):
        """
        Obtiene las líneas pendientes listas para procesar.
        
        Args:
            batch_size: Número máximo de líneas a retornar
            
        Returns:
            Recordset de líneas listas para procesar
        """
        now = fields.Datetime.now()
        
        # Buscar líneas pendientes cuya fecha programada ya pasó
        lines = self.search([
            ('state', '=', 'pending'),
            ('scheduled_date', '<=', now),
        ], limit=batch_size, order='priority desc, scheduled_date asc, id asc')
        
        return lines
