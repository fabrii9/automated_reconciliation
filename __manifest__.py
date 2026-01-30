# -*- coding: utf-8 -*-
{
    'name': "Conciliacion automatica",
    'license': 'AGPL-3',
    'summary': """
        Conciliacion automatica de cuentas bancarias
        """,
    'description': """
        Conciliacion automatica de cuentas bancarias
    """,
    'maintainer': 'fabrii9',
    'author': "Fabrii9",
    'website': "https://aftermoves.com",
    'category': 'Uncategorized',
    'version': '16.0.6.0.0',
    'depends': ['base', 'account'],
    'data': [
        'security/ir.model.access.csv',
        'views/reconciliation_config_views.xml',
        'views/queue_views.xml',
        'data/cron.xml',
    ],
}
