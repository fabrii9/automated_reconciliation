# -*- coding: utf-8 -*-

from odoo import models, fields, api
import logging

_logger = logging.getLogger(__name__)


class AutomatedReconciliationCheckpoint(models.Model):
    _name = 'automated.reconciliation.checkpoint'
    _description = 'Checkpoint de Progreso de Conciliación'
    _order = 'started_at desc'
    
    # Identificador único del batch
    batch_id = fields.Char(
        string='Batch ID',
        required=True,
        index=True,
        help='Identificador único del lote de procesamiento (timestamp)'
    )
    
    # Referencia a la configuración
    config_id = fields.Many2one(
        'automated.reconciliation.config',
        string='Configuración',
        required=True,
        ondelete='cascade',
        index=True
    )
    
    # Estado del checkpoint
    state = fields.Selection([
        ('running', 'Ejecutando'),
        ('paused', 'Pausado'),
        ('completed', 'Completado'),
        ('failed', 'Fallido')
    ], string='Estado', default='running', required=True, index=True)
    
    # Progreso
    total_lines = fields.Integer(string='Total Líneas', required=True, default=0)
    processed_lines = fields.Integer(string='Líneas Procesadas', default=0)
    progress_percentage = fields.Float(
        string='Progreso (%)',
        compute='_compute_progress_percentage',
        store=True
    )
    
    # Contadores de resultados
    success_count = fields.Integer(string='Exitosos', default=0)
    failed_count = fields.Integer(string='Fallidos', default=0)
    skipped_count = fields.Integer(string='Omitidos', default=0)
    pending_count = fields.Integer(
        string='Pendientes',
        compute='_compute_pending_count',
        store=True
    )
    
    # Tiempos
    started_at = fields.Datetime(string='Iniciado el', default=fields.Datetime.now, required=True)
    last_checkpoint_at = fields.Datetime(string='Último Checkpoint')
    completed_at = fields.Datetime(string='Completado el')
    
    # Duración total
    duration_seconds = fields.Float(
        string='Duración (s)',
        compute='_compute_duration',
        store=True
    )
    
    # Mensaje de error (si el batch falló completamente)
    error_message = fields.Text(string='Mensaje de Error')
    
    # Relación con las líneas de cola
    queue_line_ids = fields.One2many(
        'automated.reconciliation.queue.line',
        'checkpoint_id',
        string='Líneas de Cola'
    )
    
    @api.depends('processed_lines', 'total_lines')
    def _compute_progress_percentage(self):
        """Calcula el porcentaje de progreso."""
        for record in self:
            if record.total_lines > 0:
                record.progress_percentage = (record.processed_lines / record.total_lines) * 100
            else:
                record.progress_percentage = 0.0
    
    @api.depends('total_lines', 'processed_lines')
    def _compute_pending_count(self):
        """Calcula cuántas líneas quedan pendientes."""
        for record in self:
            record.pending_count = record.total_lines - record.processed_lines
    
    @api.depends('started_at', 'completed_at')
    def _compute_duration(self):
        """Calcula la duración total del procesamiento."""
        for record in self:
            if record.completed_at and record.started_at:
                delta = record.completed_at - record.started_at
                record.duration_seconds = delta.total_seconds()
            else:
                record.duration_seconds = 0.0
    
    def update_progress(self, success=0, failed=0, skipped=0):
        """
        Actualiza los contadores de progreso.
        
        Args:
            success: Número de líneas exitosas en este checkpoint
            failed: Número de líneas fallidas en este checkpoint
            skipped: Número de líneas omitidas en este checkpoint
        """
        self.ensure_one()
        
        self.write({
            'success_count': self.success_count + success,
            'failed_count': self.failed_count + failed,
            'skipped_count': self.skipped_count + skipped,
            'processed_lines': self.processed_lines + success + failed + skipped,
            'last_checkpoint_at': fields.Datetime.now(),
        })
        
        _logger.info(
            f"Checkpoint {self.batch_id}: Progreso actualizado - "
            f"{self.processed_lines}/{self.total_lines} líneas "
            f"({self.progress_percentage:.1f}%) - "
            f"✅ {self.success_count} | ❌ {self.failed_count} | ⏭️ {self.skipped_count}"
        )
    
    def mark_completed(self):
        """Marca el checkpoint como completado."""
        self.ensure_one()
        
        self.write({
            'state': 'completed',
            'completed_at': fields.Datetime.now(),
        })
        
        _logger.info(
            f"Checkpoint {self.batch_id}: Completado - "
            f"Total: {self.total_lines} líneas en {self.duration_seconds:.1f}s - "
            f"✅ {self.success_count} | ❌ {self.failed_count} | ⏭️ {self.skipped_count}"
        )
    
    def mark_failed(self, error_message):
        """
        Marca el checkpoint como fallido.
        
        Args:
            error_message: Descripción del error que causó el fallo
        """
        self.ensure_one()
        
        self.write({
            'state': 'failed',
            'error_message': error_message,
            'completed_at': fields.Datetime.now(),
        })
        
        _logger.error(f"Checkpoint {self.batch_id}: Fallido - {error_message}")
    
    def action_pause(self):
        """Pausa el procesamiento del checkpoint."""
        for record in self:
            if record.state == 'running':
                record.write({'state': 'paused'})
                _logger.info(f"Checkpoint {record.batch_id}: Pausado por el usuario")
        
        return True
    
    def action_resume(self):
        """Reanuda el procesamiento del checkpoint."""
        for record in self:
            if record.state == 'paused':
                record.write({'state': 'running'})
                _logger.info(f"Checkpoint {record.batch_id}: Reanudado por el usuario")
        
        return True
    
    def action_cancel(self):
        """Cancela el procesamiento y marca líneas pendientes como skipped."""
        for record in self:
            if record.state in ('running', 'paused'):
                # Marcar todas las líneas pendientes como skipped
                pending_lines = record.queue_line_ids.filtered(lambda l: l.state == 'pending')
                pending_lines.mark_as_skipped(reason='Cancelado por el usuario')
                
                # Actualizar el checkpoint
                record.write({
                    'state': 'completed',
                    'completed_at': fields.Datetime.now(),
                })
                
                _logger.info(f"Checkpoint {record.batch_id}: Cancelado por el usuario")
        
        return True
    
    def action_view_queue_lines(self):
        """Acción para ver las líneas de cola de este checkpoint."""
        self.ensure_one()
        
        return {
            'type': 'ir.actions.act_window',
            'name': f'Cola - {self.batch_id}',
            'res_model': 'automated.reconciliation.queue.line',
            'view_mode': 'tree,form',
            'domain': [('checkpoint_id', '=', self.id)],
            'context': {'default_checkpoint_id': self.id},
        }
    
    def action_retry_failed(self):
        """Reintenta todas las líneas fallidas de este checkpoint."""
        self.ensure_one()
        
        failed_lines = self.queue_line_ids.filtered(lambda l: l.state == 'failed')
        failed_lines.action_retry()
        
        # Si el checkpoint estaba completed/failed, volver a running
        if self.state in ('completed', 'failed'):
            self.write({'state': 'running'})
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Reintento Programado',
                'message': f'{len(failed_lines)} líneas fallidas serán reintentadas',
                'type': 'success',
                'sticky': False,
            }
        }
    
    @api.model
    def get_active_checkpoints(self):
        """
        Retorna los checkpoints que están activos (running).
        
        Returns:
            Recordset de checkpoints activos
        """
        return self.search([('state', '=', 'running')])
    
    def get_summary(self):
        """
        Retorna un resumen del estado del checkpoint.
        
        Returns:
            dict: Resumen con todas las métricas
        """
        self.ensure_one()
        
        return {
            'batch_id': self.batch_id,
            'state': self.state,
            'progress_percentage': self.progress_percentage,
            'total_lines': self.total_lines,
            'processed_lines': self.processed_lines,
            'pending_count': self.pending_count,
            'success_count': self.success_count,
            'failed_count': self.failed_count,
            'skipped_count': self.skipped_count,
            'duration_seconds': self.duration_seconds,
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
        }
