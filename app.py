from __future__ import annotations

import csv
import calendar
import io
import json
import math
import os
import re
import sqlite3
import threading
import zipfile
from collections.abc import Mapping
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import (
    Flask,
    abort,
    flash,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from openpyxl import Workbook, load_workbook
import pdfplumber
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("CRM_DATABASE", BASE_DIR / "database.db"))
DATA_DIR = BASE_DIR / "data"
MODELOS_PATH = DATA_DIR / "modelos_mensagens.json"
INSS_ESPECIES_PATH = DATA_DIR / "inss_especies_beneficios.json"
BACKUP_DIR = DATABASE.parent / "backups"
EXTENSAO_CORBAN_DIR = BASE_DIR / "integrations" / "sistemacorban-importer"
MAX_BACKUPS = 30
_backup_checked_date: str | None = None
_app_preparada = False
_app_preparacao_lock = threading.Lock()

# Pasta padrão dos documentos dos clientes. A configuração salva no CRM tem
# prioridade; CRM_ANEXOS_DIR continua disponível como fallback da instalação.
ANEXOS_BASE_DIR_PADRAO = Path(
    os.environ.get(
        "CRM_ANEXOS_DIR",
        BASE_DIR / "documentos",
    )
)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "CRM_SECRET_KEY",
    "troque-esta-chave-em-producao-local",
)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024


@app.after_request
def cache_navigation_icons(response):
    """Evita revalidar os mesmos ícones a cada troca de página do CRM."""
    if request.path.startswith("/static/icons/navigation/") and response.status_code in (200, 304):
        response.cache_control.public = True
        response.cache_control.max_age = 7 * 24 * 60 * 60
        response.cache_control.no_cache = None
    return response

DEFAULT_STATUS_ETAPAS = [
    {"nome": "Novo lead", "grupo": "geral", "ordem": 1},
    {"nome": "Em atendimento", "grupo": "geral", "ordem": 2},
    {"nome": "Simulação enviada", "grupo": "geral", "ordem": 3},
    {"nome": "Aguardando documentos", "grupo": "geral", "ordem": 4},
    {"nome": "Aguardando desbloqueio", "grupo": "geral", "ordem": 5},
    {"nome": "Aguardando inserção", "grupo": "geral", "ordem": 6},
    {"nome": "Aguardando interação", "grupo": "geral", "ordem": 7},
    {"nome": "Atuação", "grupo": "geral", "ordem": 8},
    {"nome": "Em análise", "grupo": "geral", "ordem": 9},
    {"nome": "Aguardando CIP", "grupo": "geral", "ordem": 10},
    {"nome": "Aguardando Averbação", "grupo": "geral", "ordem": 11},
    {"nome": "Averbado", "grupo": "geral", "ordem": 12},
    {"nome": "Aguardando Pagamento", "grupo": "geral", "ordem": 13},
    {"nome": "Aguardando Reapresentação", "grupo": "geral", "ordem": 14},
    {"nome": "Pago", "grupo": "geral", "ordem": 15},
    {"nome": "Perdido / Cancelado", "grupo": "geral", "ordem": 16},
]

# Fallback usado antes da criação do banco.
STATUS_LIST = [s["nome"] for s in DEFAULT_STATUS_ETAPAS]
STATUS_VENDEDOR = STATUS_LIST
STATUS_ADMINISTRATIVO = STATUS_LIST
VENDEDORAS_INICIAIS = ("Oliana", "Tatiana")
STATUS_ENCERRADOS = ["Pago", "Perdido / Cancelado"]

# Funis independentes. O produto da proposta define a qual funil ela pertence.
FUNIL_PADRAO = "padrao"
FUNIL_MARGEM = "margem"
FUNIS = {
    FUNIL_PADRAO: {"nome": "Funil Padrão", "curto": "Funil Padrão", "descricao": "Operações comuns do dia a dia."},
    FUNIL_MARGEM: {
        "nome": "Funil Margem de Aumento",
        "curto": "Margem de Aumento",
        "descricao": "Empréstimo novo com a margem anual do INSS.",
    },
}
PRODUTO_MARGEM_AUMENTO = "Margem de Aumento"
STATUS_ENCERRADOS_COMPATIVEIS = ("Pago", "Perdido / Cancelado", "Perdido", "Cancelado")
STATUS_COMISSAO_PREVISTA = (
    "Aguardando CIP",
    "Refin da Port",
    "Aguardando Averbação",
    "Averbado",
    "Aguardando Reapresentação",
)
INSS_PRAZO_PADRAO = "108_carencia"

TIPOS_CLIENTE = ["INSS", "SIAPE"]
PRODUTOS = ["Portabilidade", "Portabilidade com Refinanciamento", "Refinanciamento", "Novo", PRODUTO_MARGEM_AUMENTO, "Cartão", "Saque Complementar", "Outro"]
TAREFAS_HOJE_PRIORIDADE = ("paradas", "cip", "averbacao", "pagamento", "reapresentacao", "bloqueado", "acompanhamento")
TAREFAS_HOJE_INFO = {
    "paradas": {"titulo": "Sem interação recente", "vazia": "Nenhuma proposta sem interação recente."},
    "cip": {"titulo": "Aguardando CIP", "vazia": "Nenhuma proposta aguardando CIP."},
    "averbacao": {"titulo": "Aguardando Averbação", "vazia": "Nenhuma proposta aguardando averbação."},
    "pagamento": {"titulo": "Aguardando Pagamento", "vazia": "Nenhuma proposta aguardando pagamento."},
    "reapresentacao": {"titulo": "Reapresentação", "vazia": "Nenhuma proposta em reapresentação."},
    "bloqueado": {"titulo": "Benefício bloqueado", "vazia": "Nenhuma proposta com benefício bloqueado."},
    "acompanhamento": {"titulo": "Demais em acompanhamento", "vazia": "Nenhuma proposta em acompanhamento geral."},
}
DIAS_PARADA_OPERACIONAL = 3
TAREFA_STATUS = ("pendente", "concluida", "adiada", "cancelada")
TAREFA_PRIORIDADES = ("baixa", "normal", "alta")
TAREFA_CATEGORIAS = ("Ligação", "WhatsApp", "Conferência", "Retorno", "Pagamento", "Documentação", "Administrativo", "Outro")
AGENDA_ANTECEDENCIAS_MINUTOS = (5, 10, 15, 30, 60)
AGENDA_ANTECEDENCIA_PADRAO = 10
DASHBOARD_CAMPO_TIPOS = ("numero", "moeda", "percentual")
DASHBOARD_CAMPO_MODALIDADES = ("manual", "agregado", "formula")
DASHBOARD_CAMPO_CORES = ("azul", "verde", "laranja", "vermelho", "roxo", "neutro")
DASHBOARD_AGREGACOES = ("contagem", "soma", "media")
DASHBOARD_FORMULA_OPERACOES = {
    "somar": "Somar (+)",
    "subtrair": "Subtrair (−)",
    "multiplicar": "Multiplicar (×)",
    "dividir": "Dividir (÷)",
    "percentual_de": "Percentual de",
    "variacao_percentual": "Variação percentual",
    "media": "Média",
    "maior": "Maior valor",
    "menor": "Menor valor",
    "diferenca_absoluta": "Diferença absoluta",
}
DASHBOARD_FORMULA_OPERANDO_TIPOS = {
    "indicador": "Outro indicador",
    "valor_fixo": "Valor fixo",
    "percentual_fixo": "Percentual fixo",
}
DASHBOARD_AGREGACAO_CAMPOS = {
    "troco": "Troco",
    "comissao": "Comissão",
    "parcela_atual": "Parcela atual",
    "nova_parcela": "Nova parcela",
    "comissao_percentual": "Comissão percentual",
}
DASHBOARD_FILTRO_CAMPOS = {
    "": "Sem filtro adicional",
    "status": "Status",
    "produto": "Produto",
    "banco_digitado": "Banco digitado",
    "promotora": "Promotora",
    "valor_caiu_promotora": "Valor caiu na promotora",
    "valor_sacado": "Valor sacado",
}
DASHBOARD_INDICADORES_BASE = {
    "total": {"nome": "Propostas criadas", "tipo": "numero"},
    "pagas": {"nome": "Propostas pagas", "tipo": "numero"},
    "perdidas": {"nome": "Propostas perdidas", "tipo": "numero"},
    "troco_previsto": {"nome": "Troco previsto", "tipo": "moeda"},
    "troco_pago": {"nome": "Valor pago no mês", "tipo": "moeda"},
    "comissao_prevista": {"nome": "Comissão prevista", "tipo": "moeda"},
    "comissao_paga": {"nome": "Comissão paga no mês", "tipo": "moeda"},
    "comissao_paga_historica": {"nome": "Comissão paga no mês de encerramento", "tipo": "moeda"},
    "valor_a_sacar": {"nome": "Valor a sacar", "tipo": "moeda"},
    "falta_cair_promotora": {"nome": "Falta cair na promotora", "tipo": "moeda"},
    "valor_ja_sacado": {"nome": "Já sacado", "tipo": "moeda"},
    "saldo_em_conta": {"nome": "Saldo em conta", "tipo": "moeda"},
    "valor_a_receber": {"nome": "Valor a receber", "tipo": "moeda"},
    "valor_previsto": {"nome": "Valor previsto", "tipo": "moeda"},
}
DASHBOARD_COMPONENTES_PADRAO = {
    "total": {"nome": "Criadas no mês", "tipo": "metrica", "valor_tipo": "numero", "cor": "neutro", "ordem": 1},
    "pagas": {"nome": "Pagas no mês", "tipo": "metrica", "valor_tipo": "numero", "cor": "verde", "ordem": 2},
    "perdidas": {"nome": "Perdidas no mês", "tipo": "metrica", "valor_tipo": "numero", "cor": "vermelho", "ordem": 3},
    "troco_previsto": {"nome": "Troco previsto", "tipo": "metrica", "valor_tipo": "moeda", "cor": "azul", "ordem": 4},
    "troco_pago": {"nome": "Valor pago no mês", "tipo": "metrica", "valor_tipo": "moeda", "cor": "verde", "ordem": 5},
    "comissao_prevista": {"nome": "Comissão prevista", "tipo": "metrica", "valor_tipo": "moeda", "cor": "azul", "ordem": 6},
    "comissao_paga": {"nome": "Comissão paga no mês", "tipo": "metrica", "valor_tipo": "moeda", "cor": "verde", "ordem": 7},
    "valor_a_sacar": {"nome": "Valor a sacar", "tipo": "metrica", "valor_tipo": "moeda", "cor": "laranja", "ordem": 8},
    "falta_cair_promotora": {"nome": "Falta cair na promotora", "tipo": "metrica", "valor_tipo": "moeda", "cor": "laranja", "ordem": 9},
    "valor_ja_sacado": {"nome": "Já sacado", "tipo": "metrica", "valor_tipo": "moeda", "cor": "verde", "ordem": 10},
    "saldo_em_conta": {"nome": "Saldo em conta", "tipo": "metrica", "valor_tipo": "moeda", "cor": "azul", "ordem": 11},
    "valor_previsto": {"nome": "Valor previsto", "tipo": "metrica", "valor_tipo": "moeda", "cor": "roxo", "ordem": 12},
    "valor_a_receber": {"nome": "Valor a receber", "tipo": "metrica", "valor_tipo": "moeda", "cor": "roxo", "ordem": 13},
    "comparativo_promotoras": {"nome": "Produção por promotora", "tipo": "grafico_promotoras", "cor": "azul", "ordem": 101},
    "grafico_status": {"nome": "Propostas por status", "tipo": "grafico_barras", "dados_chave": "por_status", "cor": "azul", "ordem": 102},
    "grafico_banco": {"nome": "Propostas por banco digitado", "tipo": "grafico_barras", "dados_chave": "por_banco", "cor": "verde", "ordem": 103},
    "grafico_produto": {"nome": "Propostas por produto", "tipo": "grafico_barras", "dados_chave": "por_produto", "cor": "roxo", "ordem": 104},
    "grafico_banco_origem_pagas": {"nome": "Propostas Pagas por Banco Origem", "tipo": "grafico_barras", "dados_chave": "por_banco_origem_pagas", "cor": "verde", "ordem": 105},
    "grafico_banco_origem_reprovadas": {"nome": "Propostas Reprovadas por Banco Origem", "tipo": "grafico_barras", "dados_chave": "por_banco_origem_reprovadas", "cor": "vermelho", "ordem": 106},
}
NOTIFICACOES_IMPORTANTES_OBSERVACOES = (
    "Proposta criada%",
    "Proposta importada%",
)
DESTINOS_INTERNOS_PREFIXOS = (
    "/propostas",
    "/funil",
    "/hoje",
    "/agenda",
    "/tarefas",
    "/encerradas",
    "/dashboard",
    "/nova",
    "/simulador-inss",
    "/gerador-mensagens",
    "/converter-contatos",
    "/mensagens",
    "/configuracoes",
    "/configuracoes/status",
    "/clientes",
    "/cliente/",
    "/proposta/",
)

# Coeficientes extraídos da aba INSS do arquivo "SIMULADOR 05.06.2026.xlsx".
# Novo por valor: parcela = valor * coeficiente.
# Novo por margem: valor liberado = margem / coeficiente.
INSS_NOVO_COEFICIENTES = {
    "36": {"label": "36x", "coeficiente": 0.040573, "idade": "Até 78 anos"},
    "48": {"label": "48x", "coeficiente": 0.033523, "idade": "Até 77 anos"},
    "60": {"label": "60x", "coeficiente": 0.029420, "idade": "Até 76 anos"},
    "72": {"label": "72x", "coeficiente": 0.026789, "idade": "Até 75 anos"},
    "84": {"label": "84x", "coeficiente": 0.024995, "idade": "Até 74 anos"},
    "96": {"label": "96x", "coeficiente": 0.023720, "idade": "Até 73 anos"},
    "108": {"label": "108x", "coeficiente": 0.022227, "idade": "Até 72 anos"},
    "108_carencia": {"label": "108x com carência 90d", "coeficiente": 0.023280, "idade": "Até 71 anos"},
}
CONFIG_INSS_NOVO_COEFICIENTES = "simulador_inss_novo_coeficientes"

# Fluxo por dias corridos (base 30). A lista de tabelas foi conferida no
# NewCorban em 05/11/2026; os fatores líquidos abaixo incluem os retornos do
# simulador para o contrato de referência dessa data. As tabelas equivalentes
# reaproveitam essa calibração. Catálogo e comissões: lista Quali de 30/11/2026.
# Comissões reconferidas na lista Qualibanking de 03/12/2026 (INSS, REFIN DA PORT).
INSS_PORT_REFIN_TABELAS = {
    "675": {"nome": "PORT + REFIN 1,85% 108X MIN 6 MIL", "taxa": 1.85, "prazo": 108, "coeficiente": 0.022851712332, "comissao_percentual": 4.50, "saldo_minimo": 6000, "dias_liberacao_20261105": 0},
    "676": {"nome": "PORT + REFIN 1,83% 108X MIN 6 MIL", "taxa": 1.83, "prazo": 108, "coeficiente": 0.022676602023, "comissao_percentual": 3.00, "saldo_minimo": 6000, "dias_liberacao_20261105": 0},
    "677": {"nome": "PORT + REFIN 1,80% 108X MIN 6 MIL", "taxa": 1.80, "prazo": 108, "coeficiente": 0.022415097141, "comissao_percentual": 2.50, "saldo_minimo": 6000, "dias_liberacao_20261105": 0},
    "678": {"nome": "PORT + REFIN 1,78% 108X MIN 8 MIL", "taxa": 1.78, "prazo": 108, "coeficiente": 0.022241641955, "comissao_percentual": 1.75, "saldo_minimo": 8000, "dias_liberacao_20261105": 0},
    "679": {"nome": "PORT + REFIN 1,75% 108X MIN 8 MIL", "taxa": 1.75, "prazo": 108, "coeficiente": 0.021982144977, "comissao_percentual": 1.50, "saldo_minimo": 8000, "dias_liberacao_20261105": 0},
    "680": {"nome": "PORT + REFIN 1,85% 108X MIN 6 MIL CAR 90D", "taxa": 1.85, "prazo": 108, "coeficiente": 0.022851712332, "comissao_percentual": 5.00, "saldo_minimo": 6000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "681": {"nome": "PORT + REFIN 1,83% 108X MIN 6 MIL CAR 90D", "taxa": 1.83, "prazo": 108, "coeficiente": 0.022676602023, "comissao_percentual": 3.60, "saldo_minimo": 6000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "682": {"nome": "PORT + REFIN 1,80% 108X MIN 6 MIL CAR 90D", "taxa": 1.80, "prazo": 108, "coeficiente": 0.022415097141, "comissao_percentual": 3.00, "saldo_minimo": 6000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "683": {"nome": "PORT + REFIN 1,78% 108X MIN 8 MIL CAR 90D", "taxa": 1.78, "prazo": 108, "coeficiente": 0.022241641955, "comissao_percentual": 2.25, "saldo_minimo": 8000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "684": {"nome": "PORT + REFIN 1,75% 108X MIN 8 MIL CAR 90D", "taxa": 1.75, "prazo": 108, "coeficiente": 0.021982144977, "comissao_percentual": 2.00, "saldo_minimo": 8000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "686": {"nome": "PORT + REFIN 1,72% 108X MIN 8 MIL", "taxa": 1.72, "prazo": 108, "coeficiente": 0.021263513600, "comissao_percentual": 1.00, "saldo_minimo": 8000, "dias_liberacao_20261105": 0},
    "687": {"nome": "PORT + REFIN 1,70% 108X MIN 8 MIL", "taxa": 1.70, "prazo": 108, "coeficiente": 0.020284789914, "comissao_percentual": 1.00, "saldo_minimo": 8000},
    "688": {"nome": "PORT + REFIN 1,68% 108X MIN 8 MIL", "taxa": 1.68, "prazo": 108, "coeficiente": 0.020129646181, "comissao_percentual": 0.80, "saldo_minimo": 8000},
    "689": {"nome": "PORT + REFIN 1,66% 108X MIN 8 MIL", "taxa": 1.66, "prazo": 108, "coeficiente": 0.019975015254, "comissao_percentual": 0.50, "saldo_minimo": 8000},
    "690": {"nome": "PORT + REFIN 1,85% 108X SALDO DE 2 MIL A 5.999,99", "taxa": 1.85, "prazo": 108, "coeficiente": 0.022851712332, "comissao_percentual": 3.50, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "dias_liberacao_20261105": 0},
    "691": {"nome": "PORT + REFIN 1,83% 108X SALDO DE 2 MIL A 5.999,99", "taxa": 1.83, "prazo": 108, "coeficiente": 0.022676602023, "comissao_percentual": 3.00, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "dias_liberacao_20261105": 0},
    "692": {"nome": "PORT + REFIN 1,80% 108X SALDO DE 2 MIL A 5.999,99", "taxa": 1.80, "prazo": 108, "coeficiente": 0.022415097141, "comissao_percentual": 2.00, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "dias_liberacao_20261105": 0},
    "693": {"nome": "PORT + REFIN 1,72% 108X MIN 8 MIL CAR 90D", "taxa": 1.72, "prazo": 108, "coeficiente": 0.021263513600, "comissao_percentual": 1.50, "saldo_minimo": 8000, "carencia_dias": 90, "dias_liberacao_20261105": 5},
    "694": {"nome": "PORT + REFIN 1,70% 108X MIN 8 MIL CAR 90D", "taxa": 1.70, "prazo": 108, "coeficiente": 0.020284789914, "comissao_percentual": 1.50, "saldo_minimo": 8000, "carencia_dias": 90},
    "695": {"nome": "PORT + REFIN 1,68% 108X MIN 8 MIL CAR 90D", "taxa": 1.68, "prazo": 108, "coeficiente": 0.020129646181, "comissao_percentual": 1.30, "saldo_minimo": 8000, "carencia_dias": 90},
    "696": {"nome": "PORT + REFIN 1,66% 108X MIN 8 MIL CAR 90D", "taxa": 1.66, "prazo": 108, "coeficiente": 0.019975015254, "comissao_percentual": 1.00, "saldo_minimo": 8000, "carencia_dias": 90},
    "697": {"nome": "PORT + REFIN 1,85% 108X SALDO DE 2 MIL A 5.999,99 CAR 90D", "taxa": 1.85, "prazo": 108, "coeficiente": 0.022851712332, "comissao_percentual": 4.00, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "carencia_dias": 90},
    "698": {"nome": "PORT + REFIN 1,83% 108X SALDO DE 2 MIL A 5.999,99 CAR 90D", "taxa": 1.83, "prazo": 108, "coeficiente": 0.022676602023, "comissao_percentual": 3.50, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "carencia_dias": 90},
    "699": {"nome": "PORT + REFIN 1,80% 108X SALDO DE 2 MIL A 5.999,99 CAR 90D", "taxa": 1.80, "prazo": 108, "coeficiente": 0.022415097141, "comissao_percentual": 2.50, "saldo_minimo": 2000, "saldo_maximo": 5999.99, "carencia_dias": 90},
}

# O catálogo de 30/11 foi reativado após a conferência de troco com o
# calendário estimado e a validação dentro da tolerância aceita.
INSS_PORT_REFIN_TABELAS_ATIVAS = INSS_PORT_REFIN_TABELAS.copy()
INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL = (
    "A tabela Quali informada não está disponível. Selecione uma tabela ativa."
)

INSS_PORT_REFIN_FATORES_NEW_CORBAN_20261105 = {
    "675": 0.966361080348,
    "676": 0.966366809341,
    "677": 0.96637891261,
    "678": 0.966383834222,
    "679": 0.966394564474,
    "680": 0.966270075791,
    "681": 0.966270540989,
    "682": 0.966268473655,
    "683": 0.966269045952,
    "684": 0.966268719261,
    "686": 0.966404378949,
    "690": 0.966361080348,
    "691": 0.966366809341,
    "692": 0.96637891261,
    "693": 0.96627038108,
}
# Calendário inferido dos resultados do NewCorban de 30/11. As datas são
# específicas da referência. Os fatores conferidos individualmente só se
# aplicam quando coincidem a liberação e os dois vencimentos.
INSS_PORT_REFIN_REFERENCIA_20261130 = {
    "data_simulacao": "2026-11-30",
    "primeiro_vencimento_port": "2027-01-25",
    "sem_carencia": {
        "data_refinanciamento": "2026-12-03",
        "primeiro_vencimento_refin": "2027-02-25",
    },
    "com_carencia": {
        "data_refinanciamento": "2026-12-05",
        "primeiro_vencimento_refin": "2027-05-25",
    },
    "tabelas_com_carencia_liberadas_em_03": {"680", "681", "682", "683", "697", "698", "699"},
    "fatores": {
        "677": 0.9662671716,
        "687": 0.9662809536, "688": 0.9662809268, "689": 0.9662857812,
        "694": 0.9662725595, "695": 0.9662690233, "696": 0.9662706957,
    },
}
INSS_PORT_REFIN_TAXA_MAXIMA_PORTABILIDADE = 1.85

# Nas três taxas abaixo de 1,72%, a estimativa usa os fatores de 1,72%,
# a taxa calibrada mais próxima em cada fluxo.
INSS_PORT_REFIN_FATORES_LIQUIDOS = {
    1.66: 0.966278088217, 1.68: 0.966278088217, 1.70: 0.966278088217, 1.72: 0.966278088217,
    1.75: 0.966274070934, 1.78: 0.966271588373,
    1.80: 0.966271967086, 1.83: 0.966272403285, 1.85: 0.966269546968,
}

# Fluxo padrão conferido no NewCorban em 07/10/2026, com as duas
# operações na mesma referência. A portabilidade vence um mês depois da
# simulação e o refinanciamento no mês seguinte, como na Quali.
# Preserva as datas informadas quando as liberações são diferentes.
INSS_PORT_REFIN_FATORES_MESMO_DIA = {
    1.66: 0.966400553352, 1.68: 0.966400553352, 1.70: 0.966400553352, 1.72: 0.966400553352,
    1.75: 0.966390491308, 1.78: 0.966380568887,
    1.80: 0.966374862058, 1.83: 0.966365077533, 1.85: 0.966357868147,
}

# Fatores líquidos conferidos nas tabelas Quali para a simulação PAN de
# 03/11/2026, com liberação dois dias depois. Os valores reproduzem os trocos
# confirmados na comparação do banco para cada taxa.
INSS_PORT_REFIN_FATORES_DOIS_DIAS = {
    1.66: 0.966423209576, 1.68: 0.966423209576, 1.70: 0.966423209576, 1.72: 0.966423209576,
    1.75: 0.966410899265, 1.78: 0.966405093005,
    1.80: 0.966391596888, 1.83: 0.966380932140, 1.85: 0.966372730248,
}

# Último dia do ciclo mensal usado quando a simulação não traz um vencimento
# específico; antes de assumir uma data posterior, limitamos o padrão ao dia 25.
INSS_DIA_BENEFICIO_PADRAO = 25

INSS_PORT_REFIN_MENSAGEM_MODELO = (
    "{saudacao}! Meu nome é Poliana e falo da Facilita Brasil.\n\n"
    "Conseguimos fazer a portabilidade dos seus contratos: {banco_atual}\n\n"
    "Além disso, a parcela será reduzida: {parcela_atual} para {nova_parcela}\n\n"
    "Troco disponível: {troco}\n\n"
    "*Atenção, esse processo NÃO é um empréstimo novo, estamos reduzindo a parcela que você já paga.*\n\n"
    "Essa oferta é interessante para você hoje?\n\n"
    "https://www.facilitabrasiloficial.com.br"
)

# Cartão INSS por margem, conforme aba INSS do simulador.
INSS_CARTAO_COEFICIENTES = {
    "ate_74": {"label": "Até 74 anos", "coeficiente": 0.04465},
    "75": {"label": "75 anos", "coeficiente": 0.05450},
    "76": {"label": "76 anos", "coeficiente": 0.06654},
}

CAMPOS_PROPOSTA = [
    "nome",
    "cpf",
    "nascimento",
    "nb_matricula",
    "especie",
    "numero_proposta",
    "numero_port_vinculada",
    "numero_refin_vinculada",
    "tipo_cliente",
    "banco_atual",
    "banco_destino",
    "banco_digitado",
    "produto",
    "promotora",
    "beneficio_bloqueado",
    "valor_caiu_promotora",
    "valor_sacado",
    "data_verificacao",
    "parcela_atual",
    "nova_parcela",
    "troco",
    "comissao_percentual",
    "comissao",
    "margem_apos",
    "status",
    "responsavel",
    "telefone",
    "endereco",
    "dados_bancarios",
    "data_encerramento",
    "proxima_acao",
    "data_retorno",
    "observacoes",
]

COLUNAS_IMPORTACAO = CAMPOS_PROPOSTA.copy()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.create_function("NORMALIZAR_MATRICULA", 1, normalizar_matricula, deterministic=True)
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception: Exception | None = None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    db = get_db()
    db.execute("""
        CREATE TABLE IF NOT EXISTS nutricao_retornos (
            funil TEXT NOT NULL DEFAULT 'padrao',
            cliente_chave TEXT NOT NULL,
            dia TEXT NOT NULL,
            registrado_em TEXT NOT NULL,
            PRIMARY KEY (funil, cliente_chave, dia)
        )
    """)

    # A marcação de "nutrido hoje" passou a ser independente por funil.
    # Bases antigas tinham a chave única apenas por cliente e dia; recria a
    # tabela (é um histórico curto, mantido para o dia corrente) preservando
    # as marcações existentes no funil padrão.
    colunas_nutricao = {
        row["name"] for row in db.execute("PRAGMA table_info(nutricao_retornos)").fetchall()
    }
    if "funil" not in colunas_nutricao:
        db.execute("ALTER TABLE nutricao_retornos RENAME TO nutricao_retornos_anterior")
        db.execute(
            """
            CREATE TABLE nutricao_retornos (
                funil TEXT NOT NULL DEFAULT 'padrao',
                cliente_chave TEXT NOT NULL,
                dia TEXT NOT NULL,
                registrado_em TEXT NOT NULL,
                PRIMARY KEY (funil, cliente_chave, dia)
            )
            """
        )
        db.execute(
            """
            INSERT INTO nutricao_retornos (funil, cliente_chave, dia, registrado_em)
            SELECT 'padrao', cliente_chave, dia, registrado_em
            FROM nutricao_retornos_anterior
            """
        )
        db.execute("DROP TABLE nutricao_retornos_anterior")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS propostas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cliente_id INTEGER,
            nome TEXT NOT NULL,
            cpf TEXT,
            nascimento TEXT,
            nb_matricula TEXT,
            especie TEXT,
            numero_proposta TEXT,
            numero_port_vinculada TEXT,
            numero_refin_vinculada TEXT,
            portabilidade_id INTEGER,
            tipo_cliente TEXT,
            banco_atual TEXT,
            banco_destino TEXT,
            banco_digitado TEXT,
            produto TEXT,
            promotora TEXT,
            beneficio_bloqueado TEXT DEFAULT 'NÃO',
            valor_caiu_promotora TEXT DEFAULT 'NÃO',
            valor_sacado TEXT DEFAULT 'NÃO',
            data_verificacao TEXT,
            parcela_atual REAL DEFAULT 0,
            nova_parcela REAL DEFAULT 0,
            troco REAL DEFAULT 0,
            comissao_percentual REAL DEFAULT 0,
            comissao REAL DEFAULT 0,
            margem_apos TEXT,
            status TEXT NOT NULL DEFAULT 'Novo lead',
            responsavel TEXT,
            telefone TEXT,
            endereco TEXT,
            dados_bancarios TEXT,
            data_criacao TEXT NOT NULL,
            data_atualizacao TEXT NOT NULL,
            data_encerramento TEXT,
            proxima_acao TEXT,
            data_retorno TEXT,
            observacoes TEXT
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS historico (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposta_id INTEGER NOT NULL,
            data_hora TEXT NOT NULL,
            status_anterior TEXT,
            status_novo TEXT,
            observacao TEXT,
            FOREIGN KEY (proposta_id) REFERENCES propostas(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS notificacoes_importantes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposta_id INTEGER,
            proposta_nome TEXT,
            proposta_numero TEXT,
            tipo TEXT NOT NULL,
            titulo TEXT NOT NULL,
            mensagem TEXT NOT NULL,
            data_hora TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_notificacoes_importantes_data
        ON notificacoes_importantes(data_hora DESC, id DESC)
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS notificacoes_leitura (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            lido_ate TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS configuracoes (
            chave TEXT PRIMARY KEY,
            valor TEXT NOT NULL,
            atualizado_em TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS anotacoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposta_id INTEGER NOT NULL,
            data_hora TEXT NOT NULL,
            texto TEXT NOT NULL,
            FOREIGN KEY (proposta_id) REFERENCES propostas(id) ON DELETE CASCADE
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS anexos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposta_id INTEGER NOT NULL,
            nome_original TEXT NOT NULL,
            nome_arquivo TEXT NOT NULL,
            caminho TEXT NOT NULL,
            data_upload TEXT NOT NULL,
            FOREIGN KEY (proposta_id) REFERENCES propostas(id) ON DELETE CASCADE
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS status_etapas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            funil TEXT NOT NULL DEFAULT 'padrao',
            grupo TEXT NOT NULL DEFAULT 'administrativo',
            ordem INTEGER NOT NULL DEFAULT 0,
            ativo INTEGER NOT NULL DEFAULT 1,
            UNIQUE (funil, nome)
        )
        """
    )

    # Bases criadas antes dos funis independentes tinham "nome" como UNIQUE
    # global. Recria a tabela (são poucas linhas e nenhuma FK aponta para o id)
    # para permitir a mesma etapa em funis diferentes.
    colunas_status = {
        row["name"] for row in db.execute("PRAGMA table_info(status_etapas)").fetchall()
    }
    if "funil" not in colunas_status:
        db.execute("ALTER TABLE status_etapas RENAME TO status_etapas_anterior")
        db.execute(
            """
            CREATE TABLE status_etapas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL,
                funil TEXT NOT NULL DEFAULT 'padrao',
                grupo TEXT NOT NULL DEFAULT 'administrativo',
                ordem INTEGER NOT NULL DEFAULT 0,
                ativo INTEGER NOT NULL DEFAULT 1,
                UNIQUE (funil, nome)
            )
            """
        )
        db.execute(
            """
            INSERT INTO status_etapas (id, nome, funil, grupo, ordem, ativo)
            SELECT id, nome, 'padrao', grupo, ordem, ativo
            FROM status_etapas_anterior
            """
        )
        db.execute("DROP TABLE status_etapas_anterior")

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS modelos_mensagens (
            nome TEXT PRIMARY KEY,
            texto TEXT NOT NULL,
            ordem INTEGER NOT NULL DEFAULT 0,
            data_atualizacao TEXT
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS modelos_gerador_mensagens (
            nome TEXT PRIMARY KEY,
            texto TEXT NOT NULL,
            ordem INTEGER NOT NULL DEFAULT 0,
            data_atualizacao TEXT
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS modelos_excluidos (
            contexto TEXT NOT NULL,
            nome TEXT NOT NULL COLLATE NOCASE,
            data_exclusao TEXT NOT NULL,
            PRIMARY KEY (contexto, nome)
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS clientes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            cpf TEXT NOT NULL,
            nascimento TEXT,
            nb_matricula TEXT NOT NULL DEFAULT '',
            especie TEXT,
            telefone TEXT,
            tipo_cliente TEXT,
            endereco TEXT,
            dados_bancarios TEXT,
            data_criacao TEXT NOT NULL,
            data_atualizacao TEXT NOT NULL,
            UNIQUE(cpf, nb_matricula)
        )
        """
    )

    db.execute(
        """
        CREATE TABLE IF NOT EXISTS tarefas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            titulo TEXT NOT NULL,
            descricao TEXT,
            data_tarefa TEXT NOT NULL,
            horario TEXT,
            prioridade TEXT NOT NULL DEFAULT 'normal',
            status TEXT NOT NULL DEFAULT 'pendente',
            categoria TEXT NOT NULL DEFAULT 'Retorno',
            proposta_id INTEGER,
            criado_em TEXT NOT NULL,
            concluido_em TEXT,
            atualizado_em TEXT NOT NULL,
            notificar INTEGER NOT NULL DEFAULT 0,
            notificado_em TEXT,
            FOREIGN KEY (proposta_id) REFERENCES propostas(id) ON DELETE SET NULL
        )
        """
    )

    # Migrações incrementais: adiciona colunas em bancos criados nas versões anteriores.
    colunas_propostas = {row["name"] for row in db.execute("PRAGMA table_info(propostas)").fetchall()}
    if "cliente_id" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN cliente_id INTEGER")
    if "numero_proposta" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN numero_proposta TEXT")
    if "numero_port_vinculada" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN numero_port_vinculada TEXT")
    if "numero_refin_vinculada" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN numero_refin_vinculada TEXT")
    if "portabilidade_id" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN portabilidade_id INTEGER")
    if "comissao" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN comissao REAL DEFAULT 0")
    if "comissao_percentual" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN comissao_percentual REAL DEFAULT 0")
    if "promotora" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN promotora TEXT")
    if "beneficio_bloqueado" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN beneficio_bloqueado TEXT DEFAULT 'NÃO'")
    if "banco_digitado" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN banco_digitado TEXT")
    if "valor_caiu_promotora" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN valor_caiu_promotora TEXT DEFAULT 'NÃO'")
    if "valor_sacado" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN valor_sacado TEXT DEFAULT 'NÃO'")
    if "data_verificacao" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN data_verificacao TEXT")
    if "data_encerramento" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN data_encerramento TEXT")
    if "endereco" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN endereco TEXT")
    if "dados_bancarios" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN dados_bancarios TEXT")
    if "especie" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN especie TEXT")
    if "nascimento" not in colunas_propostas:
        db.execute("ALTER TABLE propostas ADD COLUMN nascimento TEXT")

    # Mantém o vínculo Port + Refin por ID. Os números antigos continuam
    # disponíveis para compatibilidade, mas deixam de ser necessários na tela.
    db.execute(
        """
        UPDATE propostas AS refin
        SET portabilidade_id = (
            SELECT port.id
            FROM propostas AS port
            WHERE UPPER(TRIM(COALESCE(port.produto, ''))) = 'PORTABILIDADE COM REFINANCIAMENTO'
              AND UPPER(TRIM(COALESCE(port.numero_proposta, ''))) = UPPER(TRIM(refin.numero_port_vinculada))
            ORDER BY port.id DESC
            LIMIT 1
        )
        WHERE UPPER(TRIM(COALESCE(refin.produto, ''))) = 'REFINANCIAMENTO'
          AND refin.portabilidade_id IS NULL
          AND COALESCE(TRIM(refin.numero_port_vinculada), '') <> ''
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_portabilidade_id ON propostas(portabilidade_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_data_atualizacao_id ON propostas(data_atualizacao DESC, id DESC)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_data_retorno_id ON propostas(data_retorno ASC, id DESC)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_status_data_retorno ON propostas(status, data_retorno, id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_data_criacao_id ON propostas(data_criacao DESC, id DESC)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_cliente_id ON propostas(cliente_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_historico_proposta_data ON historico(proposta_id, data_hora, id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_historico_data_id ON historico(data_hora DESC, id DESC)")

    colunas_clientes = {
        row["name"] for row in db.execute("PRAGMA table_info(clientes)").fetchall()
    }
    if "nascimento" not in colunas_clientes:
        db.execute("ALTER TABLE clientes ADD COLUMN nascimento TEXT")
    if "especie" not in colunas_clientes:
        db.execute("ALTER TABLE clientes ADD COLUMN especie TEXT")

    # Completa apenas campos vazios do cadastro do cliente com dados já
    # existentes em alguma proposta vinculada.
    db.execute(
        """
        UPDATE clientes
        SET
            nascimento = COALESCE(
                NULLIF(TRIM(nascimento), ''),
                (
                    SELECT NULLIF(TRIM(proposta.nascimento), '')
                    FROM propostas proposta
                    WHERE (
                        proposta.cliente_id = clientes.id
                        OR (
                            proposta.cpf = clientes.cpf
                            AND NORMALIZAR_MATRICULA(proposta.nb_matricula) = NORMALIZAR_MATRICULA(clientes.nb_matricula)
                        )
                    )
                      AND COALESCE(TRIM(proposta.nascimento), '') <> ''
                    ORDER BY proposta.data_atualizacao DESC, proposta.id DESC
                    LIMIT 1
                ),
                ''
            ),
            especie = COALESCE(
                NULLIF(TRIM(especie), ''),
                (
                    SELECT NULLIF(TRIM(proposta.especie), '')
                    FROM propostas proposta
                    WHERE (
                        proposta.cliente_id = clientes.id
                        OR (
                            proposta.cpf = clientes.cpf
                            AND NORMALIZAR_MATRICULA(proposta.nb_matricula) = NORMALIZAR_MATRICULA(clientes.nb_matricula)
                        )
                    )
                      AND COALESCE(TRIM(proposta.especie), '') <> ''
                    ORDER BY proposta.data_atualizacao DESC, proposta.id DESC
                    LIMIT 1
                ),
                ''
            )
        WHERE COALESCE(TRIM(nascimento), '') = ''
           OR COALESCE(TRIM(especie), '') = ''
        """
    )

    # Completa dados de cliente que ficaram vazios em refins vinculados criados
    # antes de nascimento e espécie fazerem parte desse fluxo.
    db.execute(
        """
        UPDATE propostas
        SET
            nascimento = COALESCE(
                NULLIF(TRIM(nascimento), ''),
                (
                    SELECT NULLIF(TRIM(origem.nascimento), '')
                    FROM propostas origem
                    WHERE UPPER(TRIM(origem.numero_proposta)) = UPPER(TRIM(propostas.numero_port_vinculada))
                    LIMIT 1
                ),
                ''
            ),
            especie = COALESCE(
                NULLIF(TRIM(especie), ''),
                (
                    SELECT NULLIF(TRIM(origem.especie), '')
                    FROM propostas origem
                    WHERE UPPER(TRIM(origem.numero_proposta)) = UPPER(TRIM(propostas.numero_port_vinculada))
                    LIMIT 1
                ),
                ''
            ),
            tipo_cliente = COALESCE(
                NULLIF(TRIM(tipo_cliente), ''),
                (
                    SELECT COALESCE(
                        NULLIF(TRIM(origem.tipo_cliente), ''),
                        NULLIF(TRIM(cliente.tipo_cliente), ''),
                        CASE
                            WHEN COALESCE(TRIM(origem.especie), '') <> '' THEN 'INSS'
                            ELSE NULL
                        END
                    )
                    FROM propostas origem
                    LEFT JOIN clientes cliente ON cliente.id = origem.cliente_id
                    WHERE UPPER(TRIM(origem.numero_proposta)) = UPPER(TRIM(propostas.numero_port_vinculada))
                    LIMIT 1
                ),
                ''
            )
        WHERE UPPER(TRIM(COALESCE(produto, ''))) = 'REFINANCIAMENTO'
          AND COALESCE(TRIM(numero_port_vinculada), '') <> ''
          AND (
              COALESCE(TRIM(nascimento), '') = ''
              OR COALESCE(TRIM(especie), '') = ''
              OR COALESCE(TRIM(tipo_cliente), '') = ''
          )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dashboard_campos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            tipo TEXT NOT NULL DEFAULT 'numero',
            modalidade TEXT NOT NULL DEFAULT 'manual',
            configuracao_json TEXT NOT NULL DEFAULT '{}',
            cor TEXT NOT NULL DEFAULT 'azul',
            ordem INTEGER NOT NULL DEFAULT 0,
            ativo INTEGER NOT NULL DEFAULT 1,
            criado_em TEXT NOT NULL,
            atualizado_em TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dashboard_valores_manuais (
            campo_id INTEGER NOT NULL,
            mes TEXT NOT NULL,
            valor REAL NOT NULL DEFAULT 0,
            atualizado_em TEXT NOT NULL,
            PRIMARY KEY (campo_id, mes),
            FOREIGN KEY (campo_id) REFERENCES dashboard_campos(id) ON DELETE CASCADE
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_dashboard_campos_ordem ON dashboard_campos(ativo, ordem, id)")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS dashboard_componentes (
            chave TEXT PRIMARY KEY,
            nome TEXT NOT NULL,
            cor TEXT NOT NULL DEFAULT 'neutro',
            ordem INTEGER NOT NULL DEFAULT 0,
            ativo INTEGER NOT NULL DEFAULT 1,
            atualizado_em TEXT NOT NULL
        )
        """
    )
    agora_componentes = agora_iso()
    db.executemany(
        """INSERT OR IGNORE INTO dashboard_componentes
           (chave, nome, cor, ordem, ativo, atualizado_em)
           VALUES (?, ?, ?, ?, 1, ?)""",
        [
            (chave, item["nome"], item["cor"], item["ordem"], agora_componentes)
            for chave, item in DASHBOARD_COMPONENTES_PADRAO.items()
        ],
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_dashboard_componentes_ordem ON dashboard_componentes(ativo, ordem, chave)")
    db.execute(
        """
        UPDATE propostas
        SET data_verificacao = SUBSTR(data_criacao, 1, 10)
        WHERE COALESCE(TRIM(data_verificacao), '') = ''
          AND COALESCE(TRIM(data_criacao), '') <> ''
        """
    )

    colunas_tarefas = {row["name"] for row in db.execute("PRAGMA table_info(tarefas)").fetchall()}
    if "titulo" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN titulo TEXT NOT NULL DEFAULT 'Tarefa'")
    if "descricao" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN descricao TEXT")
    if "data_tarefa" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN data_tarefa TEXT NOT NULL DEFAULT ''")
    if "horario" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN horario TEXT")
    if "prioridade" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN prioridade TEXT NOT NULL DEFAULT 'normal'")
    if "status" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN status TEXT NOT NULL DEFAULT 'pendente'")
    if "categoria" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN categoria TEXT NOT NULL DEFAULT 'Retorno'")
    if "proposta_id" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN proposta_id INTEGER")
    if "criado_em" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN criado_em TEXT NOT NULL DEFAULT ''")
    if "concluido_em" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN concluido_em TEXT")
    if "atualizado_em" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN atualizado_em TEXT NOT NULL DEFAULT ''")
    if "notificar" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN notificar INTEGER NOT NULL DEFAULT 0")
    if "notificado_em" not in colunas_tarefas:
        db.execute("ALTER TABLE tarefas ADD COLUMN notificado_em TEXT")

    db.execute("CREATE INDEX IF NOT EXISTS idx_tarefas_data_status ON tarefas(data_tarefa, status)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_tarefas_proposta ON tarefas(proposta_id)")

    qtd_status = db.execute("SELECT COUNT(*) AS total FROM status_etapas").fetchone()["total"]
    if qtd_status == 0:
        db.executemany(
            "INSERT INTO status_etapas (nome, funil, grupo, ordem, ativo) VALUES (?, 'padrao', ?, ?, 1)",
            [(item["nome"], item["grupo"], item["ordem"]) for item in DEFAULT_STATUS_ETAPAS],
        )

    # Migrações automáticas para bases criadas nas versões anteriores.
    # Assim, propostas antigas continuam aparecendo no funil novo.
    migracoes_status = {
        "Aguardando digitação": "Aguardando inserção",
        "Inserção": "Aguardando interação",
        "Contrato em andamento": "Atuação",
        "Perdido": "Perdido / Cancelado",
        "Cancelado": "Perdido / Cancelado",
    }
    for antigo, novo in migracoes_status.items():
        db.execute("UPDATE propostas SET status = ? WHERE status = ?", (novo, antigo))
        db.execute("UPDATE historico SET status_anterior = ? WHERE status_anterior = ?", (novo, antigo))
        db.execute("UPDATE historico SET status_novo = ? WHERE status_novo = ?", (novo, antigo))

    db.execute(
        """
        UPDATE propostas
        SET data_encerramento = COALESCE(
            (
                SELECT MAX(h.data_hora)
                FROM historico h
                WHERE h.proposta_id = propostas.id
                  AND h.status_novo IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
            ),
            data_atualizacao,
            data_criacao
        )
        WHERE status IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND COALESCE(TRIM(data_encerramento), '') = ''
        """
    )
    db.execute(
        """
        UPDATE propostas
        SET data_encerramento = NULL
        WHERE status NOT IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND COALESCE(TRIM(data_encerramento), '') <> ''
        """
    )

    for removido in ("Inserção", "Perdido", "Cancelado"):
        db.execute("DELETE FROM status_etapas WHERE nome = ?", (removido,))

    # A v4 usa um único funil compartilhado, sem separação por vendedor/administrativo.
    db.execute("UPDATE status_etapas SET grupo = 'geral'")

    # Garante que a etapa unificada exista mesmo em bancos antigos.
    existentes = {
        row["nome"]
        for row in db.execute(
            "SELECT nome FROM status_etapas WHERE funil = ?", (FUNIL_PADRAO,)
        ).fetchall()
    }
    for item in DEFAULT_STATUS_ETAPAS:
        if item["nome"] not in existentes:
            db.execute(
                "INSERT INTO status_etapas (nome, funil, grupo, ordem, ativo) VALUES (?, ?, ?, ?, 1)",
                (item["nome"], FUNIL_PADRAO, item["grupo"], item["ordem"]),
            )

    # O funil de Margem de Aumento nasce como cópia do funil padrão e pode ser
    # ajustado livremente em Configurações > Etapas.
    qtd_margem = db.execute(
        "SELECT COUNT(*) AS total FROM status_etapas WHERE funil = ?", (FUNIL_MARGEM,)
    ).fetchone()["total"]
    if qtd_margem == 0:
        db.execute(
            """
            INSERT INTO status_etapas (nome, funil, grupo, ordem, ativo)
            SELECT nome, ?, grupo, ordem, ativo
            FROM status_etapas
            WHERE funil = ?
            """,
            (FUNIL_MARGEM, FUNIL_PADRAO),
        )

    # v9: migra observações fixas para um diário/log de anotações.
    propostas_com_observacao = db.execute(
        """
        SELECT id, observacoes, data_criacao, data_atualizacao
        FROM propostas
        WHERE COALESCE(TRIM(observacoes), '') <> ''
        """
    ).fetchall()
    for proposta in propostas_com_observacao:
        ja_tem = db.execute(
            "SELECT id FROM anotacoes WHERE proposta_id = ? LIMIT 1",
            (proposta["id"],),
        ).fetchone()
        if not ja_tem:
            db.execute(
                "INSERT INTO anotacoes (proposta_id, data_hora, texto) VALUES (?, ?, ?)",
                (
                    proposta["id"],
                    proposta["data_atualizacao"] or proposta["data_criacao"] or agora_iso(),
                    proposta["observacoes"],
                ),
            )
    # Vendedoras compartilham o mesmo banco e o mesmo funil, mas cada proposta
    # pertence a uma responsável. O histórico existente pertence à Oliana.
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS vendedoras (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL COLLATE NOCASE UNIQUE,
            ativo INTEGER NOT NULL DEFAULT 1,
            ordem INTEGER NOT NULL DEFAULT 0,
            criado_em TEXT NOT NULL
        )
        """
    )
    seed_vendedoras = db.execute(
        "SELECT 1 FROM configuracoes WHERE chave = 'vendedoras_seed_v1'"
    ).fetchone()
    total_vendedoras = db.execute("SELECT COUNT(*) FROM vendedoras").fetchone()[0]
    if not seed_vendedoras or total_vendedoras == 0:
        for ordem, nome in enumerate(VENDEDORAS_INICIAIS, start=1):
            db.execute(
                "INSERT OR IGNORE INTO vendedoras (nome, ativo, ordem, criado_em) VALUES (?, 1, ?, ?)",
                (nome, ordem, agora_iso()),
            )
        db.execute(
            "INSERT OR IGNORE INTO configuracoes (chave, valor, atualizado_em) VALUES ('vendedoras_seed_v1', '1', ?)",
            (agora_iso(),),
        )
    # O histórico anterior não tinha vendedora (ou usava o nome de quem digitou).
    # A primeira carga fica com a vendedora padrão; depois disso nomes válidos
    # são mantidos, inclusive após renomear o cadastro.
    nomes_cadastrados = [linha["nome"] for linha in db.execute("SELECT nome FROM vendedoras").fetchall()]
    if nomes_cadastrados:
        padrao = next(
            (nome for nome in nomes_cadastrados if nome.casefold() == "oliana"),
            nomes_cadastrados[0],
        )
        marcadores = ",".join("?" for _ in nomes_cadastrados)
        db.execute(
            f"""
            UPDATE propostas
            SET responsavel = ?
            WHERE COALESCE(TRIM(responsavel), '') = ''
               OR responsavel NOT IN ({marcadores})
            """,
            (padrao, *nomes_cadastrados),
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_propostas_responsavel ON propostas(responsavel)")
        # O saldo manual existente passa a pertencer à vendedora padrão. A chave
        # antiga fica como o consolidado da visão "Todas".
        db.execute(
            """INSERT OR IGNORE INTO configuracoes (chave, valor, atualizado_em)
               SELECT ?, valor, ? FROM configuracoes
               WHERE chave = 'saldo_em_conta'""",
            (f"saldo_em_conta:{padrao}", agora_iso()),
        )

    sincronizar_modelos_banco(db)
    migrar_clientes_a_partir_de_propostas()
    db.commit()


def modelos_padrao() -> dict[str, str]:
    return {
        "Mensagem inicial": "Olá, {nome}. Tudo bem? Tenho uma simulação de {produto} para seu contrato do banco {banco_atual}, com possibilidade de redução de parcela e liberação de valor. Posso te passar os detalhes?",
        "Solicitação de documentos": "Olá, {nome}. Para seguir com sua proposta de {produto}, preciso que me envie os documentos necessários para análise. Assim que receber, dou andamento por aqui.",
        "Proposta em andamento": "Olá, {nome}. Sua proposta de {produto} está em andamento no banco {banco_digitado}. Status atual: {status}. Assim que houver atualização, te aviso.",
        "Aguardando interação": "Olá, {nome}. Sua proposta já foi digitada e agora precisamos que você conclua a assinatura digital com selfie. Assim que concluir, me avise para seguirmos acompanhando.",
        "Em análise": "Olá, {nome}. Sua proposta está em análise documental pelo banco {banco_digitado}. Sigo acompanhando e te aviso assim que houver atualização.",
        "Aguardando CIP": "Olá, {nome}. Sua proposta está aguardando retorno da CIP. Essa etapa depende da comunicação entre os bancos, mas sigo acompanhando de perto.",
        "Aguardando averbação": "Olá, {nome}. Sua proposta está aguardando averbação. Essa é uma das etapas finais antes da liberação do pagamento.",
        "Aguardando pagamento": "Olá, {nome}. Sua proposta já avançou e está aguardando pagamento pelo banco {banco_digitado}. Assim que constar pago, te aviso.",
        "Aguardando reapresentação": "Olá, {nome}. O pagamento retornou e precisamos ajustar os dados bancários para reapresentar. Pode me confirmar a conta para pagamento?",
        "Proposta paga": "Olá, {nome}. Sua proposta consta como paga. Verifique sua conta e me avise caso precise de mais alguma informação.",
        "Falta de margem": "Olá, {nome}. No momento, a análise indicou falta de margem para seguir com a proposta. Vou manter seu cadastro acompanhado para uma nova oportunidade.",
        "Recontato": "Olá, {nome}. Passando para saber se ainda tem interesse na simulação de {produto}. Posso atualizar as condições para você sem compromisso.",
    }


def garantir_modelos() -> None:
    """Mantém um arquivo de modelos como fallback/backup.

    A partir da v22, os modelos editados ficam salvos no database.db para não
    serem perdidos quando a pasta data/ for substituída em uma atualização.
    """
    DATA_DIR.mkdir(exist_ok=True)
    if MODELOS_PATH.exists():
        return
    MODELOS_PATH.write_text(json.dumps(modelos_padrao(), ensure_ascii=False, indent=2), encoding="utf-8")


def carregar_modelos_arquivo() -> dict[str, str]:
    garantir_modelos()
    try:
        dados = json.loads(MODELOS_PATH.read_text(encoding="utf-8"))
        if isinstance(dados, dict):
            return {str(k): str(v) for k, v in dados.items()}
    except Exception:
        pass
    return modelos_padrao()


def nomes_modelos_excluidos(db: sqlite3.Connection, contexto: str) -> set[str]:
    rows = db.execute(
        "SELECT nome FROM modelos_excluidos WHERE contexto = ?",
        (contexto,),
    ).fetchall()
    return {limpar_texto(row["nome"]).casefold() for row in rows}


def registrar_modelo_excluido(db: sqlite3.Connection, contexto: str, nome: Any) -> None:
    nome_limpo = limpar_texto(nome)
    if not nome_limpo:
        return
    db.execute(
        """
        INSERT INTO modelos_excluidos (contexto, nome, data_exclusao)
        VALUES (?, ?, ?)
        ON CONFLICT(contexto, nome)
        DO UPDATE SET data_exclusao = excluded.data_exclusao
        """,
        (contexto, nome_limpo, agora_iso()),
    )


def reativar_modelo_excluido(db: sqlite3.Connection, contexto: str, nome: Any) -> None:
    nome_limpo = limpar_texto(nome)
    if nome_limpo:
        db.execute(
            "DELETE FROM modelos_excluidos WHERE contexto = ? AND nome = ?",
            (contexto, nome_limpo),
        )


def sincronizar_modelos_banco(db: sqlite3.Connection) -> None:
    """Cria/preserva modelos no banco.

    Regras:
    - Se o banco ainda não tem modelos, importa do arquivo data/modelos_mensagens.json.
    - Se o banco já tem modelos, mantém os textos editados pelo usuário.
    - Novos modelos padrão podem ser adicionados em versões futuras sem apagar os existentes.
    """
    excluidos = nomes_modelos_excluidos(db, "proposta")
    existentes = db.execute("SELECT nome, texto FROM modelos_mensagens ORDER BY ordem, nome").fetchall()
    if not existentes:
        origem = carregar_modelos_arquivo()
        for ordem, (nome, texto) in enumerate(origem.items(), start=1):
            if nome.casefold() in excluidos:
                continue
            db.execute(
                """
                INSERT OR REPLACE INTO modelos_mensagens (nome, texto, ordem, data_atualizacao)
                VALUES (?, ?, ?, ?)
                """,
                (nome, texto, ordem, agora_iso()),
            )
        return

    nomes_existentes = {row["nome"] for row in existentes}
    maior_ordem = db.execute("SELECT COALESCE(MAX(ordem), 0) AS maior FROM modelos_mensagens").fetchone()["maior"]
    for nome, texto in modelos_padrao().items():
        if nome not in nomes_existentes and nome.casefold() not in excluidos:
            maior_ordem += 1
            db.execute(
                """
                INSERT INTO modelos_mensagens (nome, texto, ordem, data_atualizacao)
                VALUES (?, ?, ?, ?)
                """,
                (nome, texto, maior_ordem, agora_iso()),
            )



def modelos_gerador_padrao() -> dict[str, str]:
    return {
        "Anuência - Qualibanking (Port + Refin)": """BANCO QUALIBANKING (PORT COM REFIN)
Port + Refin
Sr. (a) {nome_maiusculo}, CPF: {cpf}, sou a {atendente}, supervisora comercial da Empresa Facilita Brasil Oficial - CNPJ 27.187.527/0001-23.
O motivo do contato é para confirmar a Port + Refin, parcela ativa de {parcela_antiga} do Banco {banco} para o Qualibanking/QI SCD. Valor do troco aproximado de {troco} no prazo de {prazo} meses.
O saldo devedor é uma estimativa aproximada e a proposta inicial ofertada poderá sofrer alterações mediante o saldo devedor real enviado por sua instituição financeira atual credora (banco originador).
Lembrando que essa operação é gratuita e a empresa não solicita nenhum valor de pagamento ou comissão (via Pix, depósito bancário ou boleto) para realização desta portabilidade.
O (a) sr. (a) confirma o envio da documentação e autoriza o andamento da proposta?
1 - SIM
2 - NÃO""",
        "Portabilidade com redução de parcela": """Olá, {nome},

Meu nome é {atendente} e entrei em contato para falar sobre a portabilidade do seu contrato, com redução da taxa de juros e liberação de troco.

Além disso, atualmente o INSS está permitindo uma carência de até 90 dias para o início do desconto da parcela após a realização da portabilidade.

Tenho uma proposta para seu contrato do Banco {banco}:

✅ Parcela reduzida de {parcela_antiga} para {parcela_nova}
✅ Regularizar sua margem negativa de {economia}
✅ Liberação de troco no valor de {troco}
✅ Carência de 90 dias, ficando até 3 meses sem o desconto dessa parcela
✅ Sua conta de recebimento permanece a mesma, pois somos conveniados ao INSS

Podemos dar prosseguimento e garantir essa redução na sua parcela?""",
        "Portabilidade apenas com troco": """Olá, {nome},

Meu nome é {atendente} e encontrei uma possibilidade de portabilidade para seu contrato do Banco {banco}.

Nessa opção, há possibilidade de liberação de troco no valor de {troco}, mantendo a operação sujeita à análise e aprovação do banco.

Posso seguir com a simulação para confirmar as condições?""",
        "Redução sem troco": """Olá, {nome}, tudo bem?

Meu nome é {atendente}. Fiz uma análise do seu contrato do Banco {banco} e encontrei uma possibilidade de redução de parcela.

✅ Parcela atual: {parcela_antiga}
✅ Nova parcela: {parcela_nova}
✅ Economia mensal estimada: {economia}

Posso seguir com a análise para confirmar essa condição?""",
        "Recontato de proposta": """Olá, {nome}. Tudo bem?

Meu nome é {atendente}. Estou passando para saber se ainda tem interesse na proposta do Banco {banco}.

Condição simulada:
✅ Parcela de {parcela_antiga} para {parcela_nova}
✅ Economia mensal de {economia}
✅ Valor liberado: {troco}

Posso atualizar essa simulação para você?""",
    }


def sincronizar_modelos_gerador_banco(db: sqlite3.Connection) -> None:
    excluidos = nomes_modelos_excluidos(db, "gerador")
    existentes = db.execute("SELECT nome FROM modelos_gerador_mensagens ORDER BY ordem, nome").fetchall()
    if not existentes:
        for ordem, (nome, texto) in enumerate(modelos_gerador_padrao().items(), start=1):
            if nome.casefold() in excluidos:
                continue
            db.execute(
                """
                INSERT OR REPLACE INTO modelos_gerador_mensagens (nome, texto, ordem, data_atualizacao)
                VALUES (?, ?, ?, ?)
                """,
                (nome, texto, ordem, agora_iso()),
            )
        return

    nomes_existentes = {row["nome"] for row in existentes}
    maior_ordem = db.execute("SELECT COALESCE(MAX(ordem), 0) AS maior FROM modelos_gerador_mensagens").fetchone()["maior"]
    for nome, texto in modelos_gerador_padrao().items():
        if nome not in nomes_existentes and nome.casefold() not in excluidos:
            maior_ordem += 1
            db.execute(
                """
                INSERT INTO modelos_gerador_mensagens (nome, texto, ordem, data_atualizacao)
                VALUES (?, ?, ?, ?)
                """,
                (nome, texto, maior_ordem, agora_iso()),
            )


def carregar_modelos_gerador() -> dict[str, str]:
    db = get_db()
    sincronizar_modelos_gerador_banco(db)
    db.commit()
    rows = db.execute("SELECT nome, texto FROM modelos_gerador_mensagens ORDER BY ordem, nome").fetchall()
    return {row["nome"]: row["texto"] for row in rows}

def criar_backup_automatico() -> None:
    """Cria um backup diário do database.db na pasta backups.

    O backup usa a API nativa do SQLite para reduzir risco de cópia inconsistente.
    Para não gerar centenas de arquivos, cria no máximo um backup por dia e mantém
    apenas os últimos MAX_BACKUPS arquivos.
    """
    global _backup_checked_date
    hoje = date.today().strftime("%Y-%m-%d")
    if _backup_checked_date == hoje:
        return
    _backup_checked_date = hoje

    if not DATABASE.exists():
        return

    try:
        BACKUP_DIR.mkdir(exist_ok=True)
        ja_existe_hoje = any(BACKUP_DIR.glob(f"database_{hoje}_*.db"))
        if ja_existe_hoje:
            return

        destino = BACKUP_DIR / f"database_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.db"
        origem_conn = sqlite3.connect(DATABASE)
        destino_conn = sqlite3.connect(destino)
        try:
            origem_conn.backup(destino_conn)
        finally:
            destino_conn.close()
            origem_conn.close()

        backups = sorted(BACKUP_DIR.glob("database_*.db"), key=lambda item: item.stat().st_mtime, reverse=True)
        for antigo in backups[MAX_BACKUPS:]:
            try:
                antigo.unlink()
            except OSError:
                pass
    except Exception as exc:
        # Não bloqueia o CRM caso o backup falhe; apenas informa no terminal.
        print(f"Aviso: não foi possível criar backup automático: {exc}")

def preparar_aplicacao() -> None:
    """Executa a preparação persistente uma única vez por processo do CRM."""
    global _app_preparada
    if _app_preparada:
        return
    with _app_preparacao_lock:
        if _app_preparada:
            return
        init_db()
        garantir_modelos()
        criar_backup_automatico()
        _app_preparada = True


@app.before_request
def preparar_app() -> None:
    # Arquivos estáticos não dependem do banco e devem ser entregues imediatamente.
    if request.endpoint != "static":
        preparar_aplicacao()


def agora_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hoje_iso() -> str:
    return date.today().strftime("%Y-%m-%d")


def limpar_texto(valor: Any) -> str:
    if valor is None:
        return ""
    return str(valor).strip()


def listar_vendedoras(apenas_ativas: bool = False) -> list[sqlite3.Row]:
    where = "WHERE ativo = 1" if apenas_ativas else ""
    return get_db().execute(
        f"SELECT * FROM vendedoras {where} ORDER BY ordem, nome COLLATE NOCASE, id"
    ).fetchall()


def vendedora_padrao() -> str:
    ativas = listar_vendedoras(apenas_ativas=True)
    if ativas:
        oliana = next((item["nome"] for item in ativas if item["nome"].casefold() == "oliana"), "")
        return oliana or ativas[0]["nome"]
    return VENDEDORAS_INICIAIS[0]


def vendedora_atual_nome() -> str | None:
    """Nome da vendedora filtrada neste navegador; None significa Todas."""
    if not has_request_context():
        return None
    selecionada = limpar_texto(session.get("vendedora_atual"))
    if selecionada.casefold() == "todas":
        return None
    nomes_ativos = {item["nome"].casefold(): item["nome"] for item in listar_vendedoras(apenas_ativas=True)}
    if selecionada.casefold() in nomes_ativos:
        return nomes_ativos[selecionada.casefold()]
    padrao = vendedora_padrao()
    session["vendedora_atual"] = padrao
    return padrao


def vendedora_para_nova_proposta() -> str:
    return vendedora_atual_nome() or vendedora_padrao()


def normalizar_vendedora(valor: Any, padrao: str | None = None) -> str:
    """Converte o nome informado para o cadastro oficial, sem criar duplicatas."""
    texto = limpar_texto(valor)
    nomes = {item["nome"].casefold(): item["nome"] for item in listar_vendedoras()}
    if texto.casefold() in nomes:
        return nomes[texto.casefold()]
    return padrao or vendedora_para_nova_proposta()


def responsavel_do_formulario(
    atual: sqlite3.Row | dict[str, Any] | None = None,
    formulario: Mapping[str, Any] | None = None,
) -> str:
    dados_atuais = dict(atual) if atual else {}
    candidato = (
        (request.form if formulario is None else formulario).get("responsavel")
        or dados_atuais.get("responsavel")
        or vendedora_para_nova_proposta()
    )
    return normalizar_vendedora(candidato)


def filtro_sql_vendedora(alias: str = "") -> tuple[str, list[Any]]:
    nome = vendedora_atual_nome()
    if nome is None:
        return "1 = 1", []
    prefixo = f"{alias}." if alias else ""
    return f"COALESCE({prefixo}responsavel, '') = ?", [nome]


def filtro_sql_tarefa_vendedora(alias_tarefa: str = "t", alias_proposta: str = "p") -> tuple[str, list[Any]]:
    """Tarefas sem proposta são compartilhadas; as vinculadas seguem a vendedora."""
    filtro, params = filtro_sql_vendedora(alias_proposta)
    if not params:
        return "1 = 1", []
    return f"({alias_tarefa}.proposta_id IS NULL OR {filtro})", params


def buscar_todas_propostas_da_vendedora() -> list[sqlite3.Row]:
    filtro, params = filtro_sql_vendedora()
    return get_db().execute(f"SELECT * FROM propostas WHERE {filtro}", params).fetchall()


@app.route("/vendedora/selecionar", methods=["POST"])
def selecionar_vendedora():
    selecionada = limpar_texto(request.form.get("vendedora"))
    if selecionada.casefold() == "todas":
        session["vendedora_atual"] = "todas"
    else:
        nomes = {item["nome"].casefold(): item["nome"] for item in listar_vendedoras(apenas_ativas=True)}
        if selecionada.casefold() not in nomes:
            flash("Escolha uma vendedora válida.", "erro")
            return redirect(url_for("funil"))
        session["vendedora_atual"] = nomes[selecionada.casefold()]
    destino = limpar_texto(request.form.get("next")) or url_for("funil")
    partes = urlsplit(destino)
    if partes.scheme or partes.netloc:
        destino = url_for("funil")
    return redirect(destino)


def normalizar_matricula(valor: Any) -> str:
    """Compara e persiste NB/matrícula sem ponto, traço ou espaços."""
    return re.sub(r"[.\-\s]+", "", limpar_texto(valor)).upper()


def primeiro_nome_banco(valor: Any) -> str:
    partes = limpar_texto(valor).split()
    if not partes:
        return ""
    if partes[0].upper().rstrip(".") in {"BANCO", "BCO"}:
        partes = partes[1:]
    while partes and partes[0].upper().rstrip(".") in {"DA", "DAS", "DE", "DO", "DOS"}:
        partes = partes[1:]
    if not partes:
        return ""
    return re.sub(r"^[^\wÀ-ÿ]+|[^\wÀ-ÿ]+$", "", partes[0], flags=re.UNICODE).upper()


def obter_configuracao(chave: str, padrao: str = "") -> str:
    registro = get_db().execute(
        "SELECT valor FROM configuracoes WHERE chave = ?",
        (chave,),
    ).fetchone()
    return limpar_texto(registro["valor"]) if registro else padrao


def salvar_configuracao(chave: str, valor: Any) -> None:
    get_db().execute(
        """INSERT INTO configuracoes (chave, valor, atualizado_em) VALUES (?, ?, ?)
           ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor, atualizado_em = excluded.atualizado_em""",
        (chave, str(valor), agora_iso()),
    )


def agenda_antecedencia_minutos() -> int:
    try:
        valor = int(obter_configuracao("agenda_antecedencia_minutos", str(AGENDA_ANTECEDENCIA_PADRAO)))
    except (TypeError, ValueError):
        valor = AGENDA_ANTECEDENCIA_PADRAO
    return valor if valor in AGENDA_ANTECEDENCIAS_MINUTOS else AGENDA_ANTECEDENCIA_PADRAO


def agenda_notificar_padrao() -> bool:
    return obter_configuracao("agenda_notificar_padrao", "0") == "1"


def agenda_alerta_info() -> dict[str, Any]:
    antecedencia = agenda_antecedencia_minutos()
    limite = (datetime.now() + timedelta(minutes=antecedencia)).strftime("%Y-%m-%d %H:%M:%S")
    registro = get_db().execute(
        """SELECT COUNT(*) AS total
           FROM tarefas
           WHERE notificar = 1
             AND status IN ('pendente', 'adiada')
             AND COALESCE(TRIM(horario), '') <> ''
             AND datetime(data_tarefa || ' ' || horario) <= datetime(?)""",
        (limite,),
    ).fetchone()
    total = int(registro["total"] or 0)
    return {"ativo": total > 0, "total": total, "antecedencia_minutos": antecedencia}


def pasta_base_anexos() -> Path:
    configurada = obter_configuracao("anexos_base_dir", "")
    if configurada:
        return Path(os.path.expandvars(os.path.expanduser(configurada)))
    return ANEXOS_BASE_DIR_PADRAO


def validar_pasta_base_anexos(valor: Any) -> tuple[Path | None, str]:
    texto = limpar_texto(valor)
    if not texto:
        return None, "Informe a pasta base dos documentos."
    caminho = Path(os.path.expandvars(os.path.expanduser(texto)))
    if not caminho.is_absolute():
        return None, "Informe um caminho absoluto, por exemplo C:\\Documentos CRM."
    if caminho.exists() and not caminho.is_dir():
        return None, "O caminho informado existe, mas não é uma pasta."
    try:
        caminho.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, f"Não foi possível acessar ou criar a pasta informada: {exc}"
    return caminho, ""


def url_interna_segura(valor: Any, fallback: str | None = None) -> str:
    destino = limpar_texto(valor)
    if destino:
        partes = urlsplit(destino)
        caminho_conhecido = partes.path == "/" or any(partes.path.startswith(prefixo) for prefixo in DESTINOS_INTERNOS_PREFIXOS)
        if (
            caminho_conhecido
            and partes.path.startswith("/")
            and not partes.path.startswith("//")
            and not partes.scheme
            and not partes.netloc
        ):
            return destino
    return fallback or "/funil"


def url_interna_com_parametros(valor: Any, fallback: str | None = None, **parametros: Any) -> str:
    destino = url_interna_segura(valor, fallback)
    partes = urlsplit(destino)
    query = dict(parse_qsl(partes.query, keep_blank_values=True))
    for chave, valor_parametro in parametros.items():
        if valor_parametro is not None and limpar_texto(valor_parametro) != "":
            query[chave] = str(valor_parametro)
    return urlunsplit(("", "", partes.path, urlencode(query), partes.fragment))


def url_origem_atual() -> str:
    destino = url_interna_segura(request.full_path.rstrip("?"), "/funil")
    partes = urlsplit(destino)
    query = [
        (chave, valor)
        for chave, valor in parse_qsl(partes.query, keep_blank_values=True)
        if chave != "destaque_proposta"
    ]
    return urlunsplit(("", "", partes.path, urlencode(query), partes.fragment))


def url_retorno_padrao() -> str:
    return url_interna_segura(request.values.get("origem") or request.values.get("next"), "/funil")


def origem_eh_hoje() -> bool:
    return urlsplit(url_retorno_padrao()).path == "/hoje"


def nome_pasta_cliente(nome: str) -> str:
    """Gera nome seguro para pasta local do cliente, preservando leitura humana."""
    base = remover_acentos(limpar_texto(nome)).upper()
    base = re.sub(r"[^A-Z0-9 _.-]", "", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    return base or "CLIENTE SEM NOME"


def pasta_cliente(proposta: sqlite3.Row | dict[str, Any]) -> Path:
    return pasta_base_anexos() / nome_pasta_cliente(proposta["nome"])


def arquivo_destino_unico(pasta: Path, nome_arquivo: str) -> Path:
    destino = pasta / nome_arquivo
    if not destino.exists():
        return destino
    stem = destino.stem
    suffix = destino.suffix
    contador = 2
    while True:
        candidato = pasta / f"{stem}_{contador}{suffix}"
        if not candidato.exists():
            return candidato
        contador += 1


def salvar_anexos_upload(proposta_id: int, proposta: sqlite3.Row | dict[str, Any], arquivos: list[Any]) -> int:
    """Salva arquivos enviados na pasta do cliente e registra no banco.

    Usado tanto na criação da proposta quanto na tela de detalhes.
    Retorna a quantidade de arquivos salvos com sucesso.
    """
    arquivos_validos = [arquivo for arquivo in arquivos if arquivo and arquivo.filename]
    if not arquivos_validos:
        return 0

    pasta = pasta_cliente(proposta)
    try:
        pasta.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        flash(f"Não foi possível criar a pasta de anexos: {exc}", "erro")
        return 0

    db = get_db()
    salvos = 0
    for arquivo in arquivos_validos:
        nome_original = arquivo.filename
        seguro = secure_filename(nome_original) or "arquivo"
        destino = arquivo_destino_unico(pasta, seguro)
        try:
            arquivo.save(destino)
        except OSError as exc:
            flash(f"Erro ao salvar {nome_original}: {exc}", "erro")
            continue
        db.execute(
            """
            INSERT INTO anexos (proposta_id, nome_original, nome_arquivo, caminho, data_upload)
            VALUES (?, ?, ?, ?, ?)
            """,
            (proposta_id, nome_original, destino.name, str(destino), agora_iso()),
        )
        salvos += 1

    db.commit()
    return salvos


def tamanho_arquivo(caminho: str) -> str:
    try:
        size = Path(caminho).stat().st_size
    except OSError:
        return ""
    unidades = ["B", "KB", "MB", "GB"]
    valor = float(size)
    for unidade in unidades:
        if valor < 1024 or unidade == unidades[-1]:
            if unidade == "B":
                return f"{int(valor)} {unidade}"
            return f"{valor:.1f} {unidade}".replace(".", ",")
        valor /= 1024


def formatar_cpf(valor: str) -> str:
    digitos = re.sub(r"\D", "", valor or "")
    if len(digitos) == 11:
        return f"{digitos[:3]}.{digitos[3:6]}.{digitos[6:9]}-{digitos[9:]}"
    return valor.strip()


def cpf_valido(valor: Any) -> bool:
    digitos = re.sub(r"\D", "", str(valor or ""))
    if len(digitos) != 11 or digitos == digitos[0] * 11:
        return False
    numeros = [int(digito) for digito in digitos]
    for tamanho in (9, 10):
        soma = sum(
            numeros[indice] * (tamanho + 1 - indice)
            for indice in range(tamanho)
        )
        verificador = (soma * 10) % 11
        if verificador == 10:
            verificador = 0
        if verificador != numeros[tamanho]:
            return False
    return True


def parse_moeda(valor: Any) -> float:
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip()
    if not texto:
        return 0.0
    texto = re.sub(r"\s+", "", texto.replace("R$", ""))
    if not texto:
        return 0.0
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"[+-]?\d{1,3}(\.\d{3})+", texto):
        texto = texto.replace(".", "")
    try:
        return float(texto)
    except ValueError:
        return 0.0


def parse_percentual(valor: Any) -> float:
    if valor is None:
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    texto = str(valor).strip().replace("%", "").replace(" ", "")
    if not texto:
        return 0.0
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return 0.0


def br_moeda(valor: Any) -> str:
    try:
        numero = float(valor or 0)
    except (TypeError, ValueError):
        numero = 0.0
    texto = f"R$ {numero:,.2f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def br_percentual(valor: Any) -> str:
    try:
        numero = float(valor or 0)
    except (TypeError, ValueError):
        numero = 0.0
    texto = f"{numero:.2f}".replace(".", ",")
    if texto.endswith(",00"):
        texto = texto[:-3]
    return f"{texto}%"


def br_data(valor: Any) -> str:
    texto = limpar_texto(valor)
    if not texto:
        return ""
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(texto, formato).strftime("%d/%m/%Y")
        except ValueError:
            pass
    return texto


def br_data_hora(valor: Any) -> str:
    texto = limpar_texto(valor)
    if not texto:
        return ""
    try:
        return datetime.strptime(texto, "%Y-%m-%d %H:%M:%S").strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return texto




def remover_acentos(texto: str) -> str:
    mapa = str.maketrans("áàâãäéèêëíìîïóòôõöúùûüçÁÀÂÃÄÉÈÊËÍÌÎÏÓÒÔÕÖÚÙÛÜÇ", "aaaaaeeeeiiiiooooouuuucAAAAAEEEEIIIIOOOOOUUUUC")
    return texto.translate(mapa)


def normalizar_bloqueado(valor: Any) -> str:
    texto = remover_acentos(limpar_texto(valor)).upper()
    if not texto:
        return "NÃO"
    if texto in {"SIM", "S", "BLOQUEADO", "BLOCK", "TRUE", "1", "YES"}:
        return "SIM"
    if texto in {"NAO", "N", "DESBLOQUEADO", "LIBERADO", "FALSE", "0", "NO"}:
        return "NÃO"
    return "SIM" if "BLOQUE" in texto and "DES" not in texto else "NÃO"


def normalizar_sim_nao(valor: Any) -> str:
    texto = remover_acentos(limpar_texto(valor)).upper()
    if texto in {"SIM", "S", "TRUE", "1", "YES", "PAGO", "SACADO", "CAIU", "OK"}:
        return "SIM"
    return "NÃO"


def parse_data_iso(valor: Any) -> str:
    if valor is None:
        return ""
    if isinstance(valor, datetime):
        return valor.strftime("%Y-%m-%d")
    if isinstance(valor, date):
        return valor.strftime("%Y-%m-%d")
    texto = limpar_texto(valor)
    if not texto:
        return ""
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(texto, formato).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return texto


def extrair_data_do_status(status_original: str, data_base: Any = None) -> str:
    texto = limpar_texto(status_original)
    match = re.search(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", texto)
    if not match:
        return ""
    dia = int(match.group(1))
    mes = int(match.group(2))
    ano_txt = match.group(3)
    if ano_txt:
        ano = int(ano_txt)
        if ano < 100:
            ano += 2000
    else:
        base_iso = parse_data_iso(data_base)
        try:
            ano = datetime.strptime(base_iso[:10], "%Y-%m-%d").year
        except ValueError:
            ano = date.today().year
    try:
        return date(ano, mes, dia).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def normalizar_status_importacao(valor: Any) -> str:
    original = limpar_texto(valor)
    if not original:
        return "Novo lead"
    texto = remover_acentos(original).upper()
    texto_sem_data = re.sub(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b", "", texto).strip()
    texto_sem_data = re.sub(r"\s+", " ", texto_sem_data)

    aliases = {
        "NOVO": "Novo lead",
        "NOVO LEAD": "Novo lead",
        "EM ATENDIMENTO": "Em atendimento",
        "SIMULACAO ENVIADA": "Simulação enviada",
        "AG DOCUMENTOS": "Aguardando documentos",
        "AG. DOCUMENTOS": "Aguardando documentos",
        "AG DESBLOQUEIO": "Aguardando desbloqueio",
        "AG. DESBLOQUEIO": "Aguardando desbloqueio",
        "AG INSERCAO": "Aguardando inserção",
        "AG. INSERCAO": "Aguardando inserção",
        "AG INTERACAO": "Aguardando interação",
        "AG. INTERACAO": "Aguardando interação",
        "AGUARDANDO INTERACAO": "Aguardando interação",
        "ATUACAO": "Atuação",
        "EM ANALISE": "Em análise",
        "AG CIP": "Aguardando CIP",
        "AG. CIP": "Aguardando CIP",
        "AG AVERBACAO": "Aguardando Averbação",
        "AG. AVERBACAO": "Aguardando Averbação",
        "AVERBADO": "Averbado",
        "AG PAGAMENTO": "Aguardando Pagamento",
        "AG. PAGAMENTO": "Aguardando Pagamento",
        "AG REAPRESENTACAO": "Aguardando Reapresentação",
        "AG. REAPRESENTACAO": "Aguardando Reapresentação",
        "PAGO": "Pago",
        "QUITADO": "Pago",
        "A RECEBER": "Aguardando Pagamento",
        "BN BLOQUEADO": "Aguardando desbloqueio",
        "BENEFICIO BLOQUEADO": "Aguardando desbloqueio",
        "EM ANDAMENTO": "Em atendimento",
        "REPROVADO": "Perdido / Cancelado",
        "REPROVADA": "Perdido / Cancelado",
        "PERDIDO": "Perdido / Cancelado",
        "CANCELADO": "Perdido / Cancelado",
    }
    if texto_sem_data in aliases:
        return aliases[texto_sem_data]
    if texto_sem_data.startswith("AG CIP") or texto_sem_data.startswith("AG. CIP"):
        return "Aguardando CIP"
    if texto_sem_data.startswith("AG INTERACAO") or texto_sem_data.startswith("AG. INTERACAO"):
        return "Aguardando interação"
    if texto_sem_data.startswith("AG AVERBACAO") or texto_sem_data.startswith("AG. AVERBACAO"):
        return "Aguardando Averbação"
    if texto_sem_data.startswith("REPROV"):
        return "Perdido / Cancelado"

    # Se o texto já corresponder a uma etapa cadastrada, preserva o nome oficial.
    for status in todos_nomes_status():
        if remover_acentos(status).upper() == texto_sem_data:
            return status
    return original


def mes_atual() -> str:
    return date.today().strftime("%Y-%m")


def filtro_propostas_mes_dashboard(
    mes: str,
    incluir_anteriores: bool = True,
) -> tuple[str, list[Any]]:
    """Mantém pendências antigas no mês atual, salvo quando o filtro as exclui."""
    if mes != mes_atual() or not incluir_anteriores:
        return "substr(data_criacao, 1, 7) = ?", [mes]
    placeholders = ", ".join("?" for _ in STATUS_ENCERRADOS_COMPATIVEIS)
    return (
        "("
        "substr(data_criacao, 1, 7) = ? OR "
        "(substr(data_criacao, 1, 7) < ? "
        "AND COALESCE(TRIM(data_criacao), '') <> '' "
        f"AND status NOT IN ({placeholders}))"
        ")",
        [mes, mes, *STATUS_ENCERRADOS_COMPATIVEIS],
    )


def filtro_encerradas_mes(mes: str) -> tuple[str, list[Any]]:
    """Filtra encerradas pelo mês, migrando comissões pendentes para o mês atual.

    A comissão paga que ainda não foi sacada aparece somente no mês atual.
    Ao ser marcada como sacada, volta a aparecer apenas no mês de encerramento.
    """
    data_encerramento = "COALESCE(data_encerramento, data_atualizacao, data_criacao)"
    filtro_data = f"substr({data_encerramento}, 1, 7)"
    if mes == mes_atual():
        return (
            "("
            f"{filtro_data} = ? OR ("
            "status = 'Pago' "
            "AND COALESCE(valor_sacado, 'NÃO') != 'SIM' "
            f"AND COALESCE(TRIM({filtro_data}), '') <> '' "
            f"AND {filtro_data} < ?"
            "))"
        ), [mes, mes]
    return (
        "("
        f"{filtro_data} = ? "
        "AND NOT (status = 'Pago' AND COALESCE(valor_sacado, 'NÃO') != 'SIM')"
        ")"
    ), [mes]


def status_encerrado(status: str) -> bool:
    return limpar_texto(status) in STATUS_ENCERRADOS


def data_encerramento_para_status(status_anterior: str | None, status_novo: str | None, data_atual: Any = None) -> str | None:
    if status_encerrado(status_novo or ""):
        return limpar_texto(data_atual) or agora_iso()
    return None


def produto_portabilidade(produto: Any) -> bool:
    texto = remover_acentos(limpar_texto(produto)).casefold()
    return texto in {"portabilidade", "portabilidade com refinanciamento"}


def banco_digitado_exibicao(proposta: Any) -> str:
    try:
        dados = dict(proposta)
    except Exception:
        dados = proposta or {}
    return limpar_texto(dados.get("banco_digitado"))


def status_ativos(funil: str = FUNIL_PADRAO) -> list[str]:
    return [status for status in nomes_status(funil) if status not in STATUS_ENCERRADOS]


def buscar_propostas_funil(mes: str = "", funil: str = FUNIL_PADRAO) -> list[sqlite3.Row]:
    filtro_funil, parametros_funil = filtro_sql_funil(funil)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    if mes:
        return get_db().execute(
            f"""SELECT * FROM propostas
               WHERE substr(data_criacao, 1, 7) = ? AND {filtro_funil} AND {filtro_vendedora}
               ORDER BY data_retorno ASC, id DESC""",
            (mes, *parametros_funil, *parametros_vendedora),
        ).fetchall()
    return get_db().execute(
        f"SELECT * FROM propostas WHERE {filtro_funil} AND {filtro_vendedora} ORDER BY data_retorno ASC, id DESC",
        (*parametros_funil, *parametros_vendedora),
    ).fetchall()


def resumo_coluna_funil(status: str, mes: str = "", funil: str = FUNIL_PADRAO) -> dict[str, Any]:
    status_visiveis = status_ativos(funil)
    propostas = buscar_propostas_funil(mes, funil)
    _, totais_status = agrupar_cards_funil(propostas, status_visiveis)
    resumo = totais_status.get(status, {"qtd": 0, "comissao": 0.0})
    return {
        "quantidade": int(resumo["qtd"] or 0),
        "comissao": br_moeda(float(resumo["comissao"] or 0)),
    }


def resposta_status_json(
    sucesso: bool,
    mensagem: str,
    proposta_id: int | None = None,
    etapa_origem: str | None = None,
    etapa_destino: str | None = None,
    status_http: int = 200,
):
    payload: dict[str, Any] = {
        "success": sucesso,
        "ok": sucesso,
        "message": mensagem,
    }
    if not sucesso:
        payload["erro"] = mensagem
    if proposta_id is not None:
        payload["proposta_id"] = proposta_id
    if etapa_origem is not None:
        payload["etapa_origem"] = etapa_origem
    if etapa_destino is not None:
        payload["etapa_destino"] = etapa_destino
    if etapa_origem is not None and etapa_destino is not None:
        mes_funil = limpar_texto(request.form.get("mes_funil"))
        funil_funil = limpar_texto(request.form.get("funil"))
        payload["colunas"] = {
            "origem": resumo_coluna_funil(etapa_origem, mes_funil, funil_funil),
            "destino": resumo_coluna_funil(etapa_destino, mes_funil, funil_funil),
        }
    return jsonify(payload), status_http


def mes_nome_para_numero(nome: str) -> int | None:
    texto = remover_acentos(limpar_texto(nome)).upper()
    mapa = {
        "JANEIRO": 1, "FEVEREIRO": 2, "MARCO": 3, "MARÇO": 3,
        "ABRIL": 4, "MAIO": 5, "JUNHO": 6, "JULHO": 7,
        "AGOSTO": 8, "SETEMBRO": 9, "OUTUBRO": 10,
        "NOVEMBRO": 11, "DEZEMBRO": 12,
    }
    return mapa.get(texto)


def nome_mes_pt(mes: str) -> str:
    nomes = [
        "JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
        "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO",
    ]
    try:
        numero = int((mes or "").split("-")[1])
        return nomes[numero - 1]
    except Exception:
        return ""


def linha_no_mes(row: dict[str, Any], mes_importacao: str) -> bool:
    if not mes_importacao:
        return True
    data_iso = parse_data_iso(row.get("data_criacao"))
    if not data_iso:
        # Sem data: importa para não descartar manualmente uma linha válida.
        return True
    return data_iso[:7] == mes_importacao


def normalizar_produto_importacao(valor: Any) -> str:
    original = limpar_texto(valor)
    texto = remover_acentos(original).upper()
    texto = re.sub(r"\s+PAGO\s*$", "", texto).strip()
    aliases = {
        "PORT": "Portabilidade",
        "PORT PURA": "Portabilidade",
        "PORTABILIDADE": "Portabilidade",
        "PORT COM REFIN": "Portabilidade com Refinanciamento",
        "PORT + REFIN": "Portabilidade com Refinanciamento",
        "PORT/REFIN": "Portabilidade com Refinanciamento",
        "PORTABILIDADE COM REFIN": "Portabilidade com Refinanciamento",
        "PORTABILIDADE COM REFINANCIAMENTO": "Portabilidade com Refinanciamento",
        "REFIN": "Refinanciamento",
        "REFIN DA PORT": "Refinanciamento",
        "REFINANCIAMENTO": "Refinanciamento",
        "NOVO": "Novo",
        "MARGEM DE AUMENTO": PRODUTO_MARGEM_AUMENTO,
        "MARGEM AUMENTO": PRODUTO_MARGEM_AUMENTO,
        "AUMENTO DE MARGEM": PRODUTO_MARGEM_AUMENTO,
        "MARGEM": PRODUTO_MARGEM_AUMENTO,
        "NOVO MARGEM": PRODUTO_MARGEM_AUMENTO,
        "CARTAO": "Cartão",
        "RCC": "Cartão",
        "RMC": "Cartão",
        "SAQUE COMPLEMENTAR": "Saque Complementar",
        "SAQUE": "Saque Complementar",
    }
    return aliases.get(texto, original or "Outro")


def texto_planilha(valor: Any) -> str:
    if valor is None:
        return ""
    if isinstance(valor, float) and valor.is_integer():
        return str(int(valor))
    return limpar_texto(valor)

def registrar_historico(proposta_id: int, anterior: str | None, novo: str | None, observacao: str, *, confirmar: bool = True) -> None:
    db = get_db()
    db.execute(
        """
        INSERT INTO historico (proposta_id, data_hora, status_anterior, status_novo, observacao)
        VALUES (?, ?, ?, ?, ?)
        """,
        (proposta_id, agora_iso(), anterior, novo, observacao),
    )
    if confirmar:
        db.commit()


def registrar_notificacao_importante(
    *,
    proposta_id: int | None,
    proposta_nome: str | None,
    proposta_numero: str | None,
    tipo: str,
    titulo: str,
    mensagem: str,
    data_hora: str | None = None,
) -> None:
    get_db().execute(
        """
        INSERT INTO notificacoes_importantes
            (proposta_id, proposta_nome, proposta_numero, tipo, titulo, mensagem, data_hora)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (proposta_id, proposta_nome, proposta_numero, tipo, titulo, mensagem, data_hora or agora_iso()),
    )
    get_db().commit()


def tipo_notificacao_historico(status_anterior: str | None, status_novo: str | None, observacao: str | None) -> tuple[str, str, str]:
    anterior = limpar_texto(status_anterior)
    novo = limpar_texto(status_novo)
    texto_observacao = limpar_texto(observacao)
    mudou_status = bool(anterior and novo and anterior != novo)

    if texto_observacao.startswith("Proposta criada") or texto_observacao.startswith("Proposta importada"):
        detalhe = f"{texto_observacao}. Status inicial: {novo}." if novo else texto_observacao
        return "proposta_criada", "Proposta criada", detalhe or "Nova proposta adicionada ao CRM."
    if novo == "Pago" and mudou_status:
        return "paga", "Proposta marcada como paga", f"De {anterior} para {novo}."
    if novo in {"Perdido / Cancelado", "Perdido", "Cancelado"} and mudou_status:
        return "reprovada", "Proposta reprovada/perdida", f"De {anterior} para {novo}."
    if novo == "Aguardando Reapresentação" and mudou_status:
        return "reapresentacao", "Aguardando reapresentação", f"De {anterior} para {novo}."
    if mudou_status:
        return "etapa", "Etapa alterada", f"De {anterior} para {novo}."
    return "alteracao", "Alteração importante", texto_observacao or "Proposta atualizada."


def notificacoes_lidas_ate() -> str:
    row = get_db().execute("SELECT lido_ate FROM notificacoes_leitura WHERE id = 1").fetchone()
    return row["lido_ate"] if row else ""


def marcar_todas_notificacoes_lidas() -> None:
    db = get_db()
    agora = agora_iso()
    atualizado = db.execute("UPDATE notificacoes_leitura SET lido_ate = ? WHERE id = 1", (agora,))
    if atualizado.rowcount == 0:
        db.execute("INSERT INTO notificacoes_leitura (id, lido_ate) VALUES (1, ?)", (agora,))
    db.commit()


def carregar_notificacoes_importantes(limite: int = 8) -> list[dict[str, Any]]:
    filtros_observacao = " OR ".join("h.observacao LIKE ?" for _ in NOTIFICACOES_IMPORTANTES_OBSERVACOES)
    db = get_db()
    lido_ate = notificacoes_lidas_ate()
    historicos = db.execute(
        f"""
        SELECT
            h.id,
            h.proposta_id,
            h.data_hora,
            h.status_anterior,
            h.status_novo,
            h.observacao,
            p.nome AS proposta_nome,
            p.numero_proposta AS proposta_numero
        FROM historico h
        LEFT JOIN propostas p ON p.id = h.proposta_id
        WHERE (
            COALESCE(h.status_anterior, '') <> ''
            AND COALESCE(h.status_novo, '') <> ''
            AND h.status_anterior <> h.status_novo
        )
        OR ({filtros_observacao})
        ORDER BY h.data_hora DESC, h.id DESC
        LIMIT ?
        """,
        (*NOTIFICACOES_IMPORTANTES_OBSERVACOES, limite * 2),
    ).fetchall()
    notificacoes_salvas = db.execute(
        """
        SELECT
            id,
            proposta_id,
            proposta_nome,
            proposta_numero,
            tipo,
            titulo,
            mensagem,
            data_hora
        FROM notificacoes_importantes
        ORDER BY data_hora DESC, id DESC
        LIMIT ?
        """,
        (limite * 2,),
    ).fetchall()
    lembretes_agenda = db.execute(
        """
        SELECT t.id, t.titulo, t.descricao, t.data_tarefa, t.horario, t.notificado_em,
               p.nome AS proposta_nome, p.numero_proposta AS proposta_numero
        FROM tarefas t
        LEFT JOIN propostas p ON p.id = t.proposta_id
        WHERE t.notificar = 1
          AND t.status IN ('pendente', 'adiada')
          AND COALESCE(t.horario, '') <> ''
          AND datetime(t.data_tarefa || ' ' || t.horario) <= datetime(?)
        ORDER BY t.data_tarefa DESC, t.horario DESC, t.id DESC
        LIMIT ?
        """,
        (agora_iso(), limite),
    ).fetchall()

    notificacoes: list[dict[str, Any]] = []
    for h in historicos:
        tipo, titulo, mensagem = tipo_notificacao_historico(
            h["status_anterior"],
            h["status_novo"],
            h["observacao"],
        )
        notificacoes.append(
            {
                "id": f"historico-{h['id']}",
                "proposta_id": h["proposta_id"],
                "proposta_nome": h["proposta_nome"],
                "proposta_numero": h["proposta_numero"],
                "tipo": tipo,
                "titulo": titulo,
                "mensagem": mensagem,
                "data_hora": h["data_hora"],
                "lida": bool(lido_ate and h["data_hora"] <= lido_ate),
                "url": url_for("detalhe_proposta", proposta_id=h["proposta_id"], origem=url_origem_atual()),
            }
        )
    for n in notificacoes_salvas:
        url = url_for("detalhe_proposta", proposta_id=n["proposta_id"], origem=url_origem_atual()) if n["proposta_id"] else url_for("index")
        notificacoes.append(
            {
                "id": f"notificacao-{n['id']}",
                "proposta_id": n["proposta_id"],
                "proposta_nome": n["proposta_nome"],
                "proposta_numero": n["proposta_numero"],
                "tipo": n["tipo"],
                "titulo": n["titulo"],
                "mensagem": n["mensagem"],
                "data_hora": n["data_hora"],
                "lida": bool(lido_ate and n["data_hora"] <= lido_ate),
                "url": url,
            }
        )

    for tarefa in lembretes_agenda:
        data_hora = tarefa["notificado_em"] or agora_iso()
        detalhes = f"Horário: {tarefa['horario']}."
        if tarefa["descricao"]:
            detalhes += f" {tarefa['descricao']}"
        notificacoes.append(
            {
                "id": f"lembrete-{tarefa['id']}",
                "proposta_id": None,
                "proposta_nome": tarefa["proposta_nome"] or "Tarefa sem proposta vinculada",
                "proposta_numero": tarefa["proposta_numero"],
                "tipo": "lembrete",
                "titulo": "Lembrete de agenda",
                "mensagem": f"{tarefa['titulo']}. {detalhes}",
                "data_hora": data_hora,
                "lida": bool(tarefa["notificado_em"] and lido_ate and data_hora <= lido_ate),
                "url": url_for("editar_tarefa", tarefa_id=tarefa["id"], origem=url_origem_atual()),
            }
        )

    notificacoes.sort(key=lambda item: (item["data_hora"], str(item["id"])), reverse=True)
    return notificacoes[:limite]


def registrar_anotacao(proposta_id: int, texto: str, data_hora: str | None = None, *, confirmar: bool = True) -> None:
    texto = limpar_texto(texto)
    if not texto:
        return
    db = get_db()
    db.execute(
        """
        INSERT INTO anotacoes (proposta_id, data_hora, texto)
        VALUES (?, ?, ?)
        """,
        (proposta_id, data_hora or agora_iso(), texto),
    )
    db.execute(
        "UPDATE propostas SET observacoes = ?, data_atualizacao = ? WHERE id = ?",
        (texto, agora_iso(), proposta_id),
    )
    if confirmar:
        db.commit()


def normalizar_funil(valor: Any) -> str:
    return FUNIL_MARGEM if limpar_texto(valor) == FUNIL_MARGEM else FUNIL_PADRAO


def funil_do_produto(produto: Any) -> str:
    chave = remover_acentos(limpar_texto(produto)).upper()
    marcador = remover_acentos(PRODUTO_MARGEM_AUMENTO).upper()
    return FUNIL_MARGEM if chave == marcador else FUNIL_PADRAO


def funil_da_proposta(proposta: sqlite3.Row | dict[str, Any] | None) -> str:
    if not proposta:
        return FUNIL_PADRAO
    try:
        produto = proposta["produto"]
    except (KeyError, IndexError, TypeError):
        produto = ""
    return funil_do_produto(produto)


def filtro_sql_funil(funil: str) -> tuple[str, tuple[Any, ...]]:
    """Separa as propostas de um funil pelo produto (fonte única da verdade)."""
    marcador = remover_acentos(PRODUTO_MARGEM_AUMENTO).upper()
    if normalizar_funil(funil) == FUNIL_MARGEM:
        return "UPPER(TRIM(COALESCE(produto, ''))) = ?", (marcador,)
    return "UPPER(TRIM(COALESCE(produto, ''))) <> ?", (marcador,)


def renomear_status_propostas(funil: str, nome_antigo: str, nome_novo: str) -> None:
    """Renomeia uma etapa somente nas propostas (e histórico) do funil informado."""
    db = get_db()
    filtro_funil, parametros_funil = filtro_sql_funil(funil)
    db.execute(
        f"UPDATE propostas SET status = ? WHERE status = ? AND {filtro_funil}",
        (nome_novo, nome_antigo, *parametros_funil),
    )
    db.execute(
        f"""
        UPDATE historico SET status_anterior = ?
        WHERE status_anterior = ?
          AND proposta_id IN (SELECT id FROM propostas WHERE {filtro_funil})
        """,
        (nome_novo, nome_antigo, *parametros_funil),
    )
    db.execute(
        f"""
        UPDATE historico SET status_novo = ?
        WHERE status_novo = ?
          AND proposta_id IN (SELECT id FROM propostas WHERE {filtro_funil})
        """,
        (nome_novo, nome_antigo, *parametros_funil),
    )


def funil_atual() -> str:
    """Funil pedido na URL/formulário ou, na ausência dele, o último usado na sessão."""
    funil = limpar_texto(request.values.get("funil"))
    if funil:
        funil = normalizar_funil(funil)
        session["funil_atual"] = funil
        return funil
    return normalizar_funil(session.get("funil_atual"))


def carregar_status_etapas(funil: str = FUNIL_PADRAO) -> list[sqlite3.Row]:
    db = get_db()
    return db.execute(
        "SELECT * FROM status_etapas WHERE ativo = 1 AND funil = ? ORDER BY ordem ASC, id ASC",
        (normalizar_funil(funil),),
    ).fetchall()


def nomes_status(funil: str = FUNIL_PADRAO) -> list[str]:
    nomes = [row["nome"] for row in carregar_status_etapas(funil)]
    return nomes or STATUS_LIST


def status_padrao(funil: str = FUNIL_PADRAO) -> str:
    lista = nomes_status(funil)
    return lista[0] if lista else "Novo lead"


def status_valido(status: str, funil: str = FUNIL_PADRAO) -> bool:
    return status in nomes_status(funil)


def status_por_funil() -> dict[str, list[str]]:
    """Etapas de cada funil, usadas pelo formulário para trocar as opções."""
    return {chave: nomes_status(chave) for chave in FUNIS}


def todos_nomes_status() -> list[str]:
    """Todas as etapas cadastradas, sem repetir nomes entre os funis."""
    vistos: list[str] = []
    for chave in FUNIS:
        for nome in nomes_status(chave):
            if nome not in vistos:
                vistos.append(nome)
    return vistos


def status_entrada_proposta(funil: str = FUNIL_PADRAO) -> str:
    funil = normalizar_funil(funil)
    status = "Aguardando inserção"
    db = get_db()
    existente = db.execute(
        "SELECT id, ativo FROM status_etapas WHERE nome = ? AND funil = ?", (status, funil)
    ).fetchone()
    if existente:
        if not existente["ativo"]:
            db.execute("UPDATE status_etapas SET ativo = 1 WHERE id = ?", (existente["id"],))
            db.commit()
        return status

    proxima_ordem = db.execute(
        "SELECT COALESCE(MAX(ordem), 0) + 1 AS ordem FROM status_etapas WHERE funil = ?",
        (funil,),
    ).fetchone()["ordem"]
    db.execute(
        "INSERT INTO status_etapas (nome, funil, grupo, ordem, ativo) VALUES (?, ?, 'geral', ?, 1)",
        (status, funil, proxima_ordem),
    )
    db.commit()
    return status

def dados_formulario(
    proposta_atual: sqlite3.Row | dict[str, Any] | None = None,
    formulario: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if formulario is None:
        formulario = request.form
    produto_formulario = limpar_texto(formulario.get("produto"))
    funil_formulario = funil_do_produto(produto_formulario)
    status = limpar_texto(formulario.get("status")) or "Novo lead"
    if not status_valido(status, funil_formulario):
        status = status_padrao(funil_formulario)
    atual = dict(proposta_atual) if proposta_atual else {}
    dados = {
        "nome": limpar_texto(formulario.get("nome")), "cpf": formatar_cpf(limpar_texto(formulario.get("cpf"))),
        "nascimento": limpar_texto(formulario.get("nascimento")),
        "nb_matricula": normalizar_matricula(formulario.get("nb_matricula")), "especie": limpar_texto(formulario.get("especie")), "numero_proposta": limpar_texto(formulario.get("numero_proposta")),
        "numero_port_vinculada": limpar_texto(atual.get("numero_port_vinculada")), "numero_refin_vinculada": limpar_texto(atual.get("numero_refin_vinculada")),
        "tipo_cliente": limpar_texto(formulario.get("tipo_cliente")), "banco_atual": limpar_texto(formulario.get("banco_atual")),
        "banco_destino": limpar_texto(formulario.get("banco_destino")), "banco_digitado": limpar_texto(formulario.get("banco_digitado")),
        "produto": produto_formulario, "promotora": limpar_texto(formulario.get("promotora")),
        "beneficio_bloqueado": normalizar_bloqueado(formulario.get("beneficio_bloqueado")), "valor_caiu_promotora": normalizar_sim_nao(formulario.get("valor_caiu_promotora")),
        "valor_sacado": normalizar_sim_nao(formulario.get("valor_sacado")), "parcela_atual": parse_moeda(formulario.get("parcela_atual")),
        "nova_parcela": parse_moeda(formulario.get("nova_parcela")), "troco": parse_moeda(formulario.get("troco")),
        "comissao_percentual": parse_percentual(formulario.get("comissao_percentual")), "comissao": parse_moeda(formulario.get("comissao")),
        "margem_apos": limpar_texto(formulario.get("margem_apos")), "status": status,
        "responsavel": responsavel_do_formulario(proposta_atual, formulario),
        "telefone": limpar_texto(formulario.get("telefone")), "endereco": limpar_texto(formulario.get("endereco")),
        "dados_bancarios": limpar_texto(formulario.get("dados_bancarios")), "proxima_acao": "",
        "data_retorno": limpar_texto(formulario.get("data_retorno")), "observacoes": limpar_texto(formulario.get("observacoes")),
        "refin_numero_proposta": limpar_texto(formulario.get("refin_numero_proposta")),
        "refin_troco": parse_moeda(formulario.get("refin_troco")),
        "refin_comissao_percentual": parse_percentual(formulario.get("refin_comissao_percentual")),
        "refin_comissao": parse_moeda(formulario.get("refin_comissao")),
    }
    if not produto_tem_campos_portabilidade(dados["produto"]):
        dados["banco_atual"] = ""
        dados["nova_parcela"] = 0
        dados["margem_apos"] = ""
    if not produto_tem_campos_vinculo(dados["produto"]):
        refin_vinculado = proposta_eh_refin_vinculado(atual)
        if refin_vinculado:
            dados["numero_port_vinculada"] = limpar_texto(atual.get("numero_port_vinculada"))
            dados["numero_refin_vinculada"] = ""
        else:
            dados["numero_port_vinculada"] = ""
            dados["numero_refin_vinculada"] = ""
    return dados




def dados_nova_proposta() -> dict[str, Any]:
    return dados_formulario()


def proposta_vazia(status: str | None = None, funil: str = FUNIL_PADRAO) -> dict[str, Any]:
    proposta = {campo: "" for campo in CAMPOS_PROPOSTA}
    proposta["responsavel"] = vendedora_para_nova_proposta()
    proposta["status"] = status or status_entrada_proposta(funil)
    proposta["beneficio_bloqueado"] = "NÃO"
    proposta["valor_caiu_promotora"] = "NÃO"
    proposta["valor_sacado"] = "NÃO"
    return proposta


def validar_nova_proposta(dados: dict[str, Any]) -> list[str]:
    obrigatorios = [
        ("nome", "Nome"),
        ("cpf", "CPF"),
        ("nb_matricula", "Benefício (NB/Matrícula)"),
        ("produto", "Produto"),
        ("telefone", "Telefone"),
    ]
    return [rotulo for campo, rotulo in obrigatorios if not limpar_texto(dados.get(campo))]

def chave_cliente(cpf: Any, nb_matricula: Any) -> tuple[str, str]:
    """Retorna a chave lógica do cliente.

    A chave é CPF + matrícula. Quando a matrícula está vazia, usamos string vazia
    para permitir reaproveitamento em cadastros antigos, mas o ideal é preencher a matrícula.
    """
    return formatar_cpf(limpar_texto(cpf)), normalizar_matricula(nb_matricula)


def reaproveitar_cadastro_cliente(dados: dict[str, Any]) -> dict[str, Any]:
    """Reaproveita somente os dados cadastrais do cliente em uma nova proposta."""
    cpf, nb = chave_cliente(dados.get("cpf"), dados.get("nb_matricula"))
    if not cpf:
        return dados

    cliente = get_db().execute(
        """
        SELECT nome, cpf, nascimento, nb_matricula, especie, telefone,
               tipo_cliente, endereco, dados_bancarios
        FROM clientes
        WHERE cpf = ? AND NORMALIZAR_MATRICULA(nb_matricula) = ?
        LIMIT 1
        """,
        (cpf, nb),
    ).fetchone()
    if not cliente:
        return dados

    resultado = dict(dados)
    for campo in (
        "nome", "cpf", "nascimento", "nb_matricula", "especie", "telefone",
        "tipo_cliente", "endereco", "dados_bancarios",
    ):
        # O telefone informado nesta nova proposta é mais recente que o cadastro
        # reaproveitado. O cadastro antigo entra somente quando o campo está vazio.
        if campo == "telefone" and limpar_texto(resultado.get("telefone")):
            continue
        valor_cadastrado = cliente[campo]
        if limpar_texto(valor_cadastrado):
            resultado[campo] = valor_cadastrado
    return resultado


def reaproveitar_cadastro_cliente_por_matricula(dados: dict[str, Any]) -> dict[str, Any]:
    """Reaproveita o cadastro já existente quando o simulador só possui o NB."""
    nb = normalizar_matricula(dados.get("nb_matricula"))
    if not nb:
        return dados

    cliente = get_db().execute(
        """
        SELECT nome, cpf, nascimento, nb_matricula, especie, telefone,
               tipo_cliente, endereco, dados_bancarios
        FROM clientes
        WHERE NORMALIZAR_MATRICULA(nb_matricula) = ?
        ORDER BY data_atualizacao DESC, id DESC
        LIMIT 1
        """,
        (nb,),
    ).fetchone()
    if not cliente:
        return dados

    resultado = dict(dados)
    for campo in (
        "nome", "cpf", "nascimento", "nb_matricula", "especie", "telefone",
        "tipo_cliente", "endereco", "dados_bancarios",
    ):
        # O telefone preenchido durante a simulação é mais recente que o cadastro.
        if campo == "telefone" and limpar_texto(resultado.get("telefone")):
            continue
        valor_cadastrado = cliente[campo]
        if limpar_texto(valor_cadastrado):
            resultado[campo] = valor_cadastrado
    return resultado


# Campos cadastrais que podem ser complementados com a base do Corban.
# Telefone não entra: a extensão não o extrai e o número informado no CRM é
# sempre tratado como o mais recente.
CAMPOS_CORBAN = (
    "nome",
    "cpf",
    "nascimento",
    "nb_matricula",
    "especie",
    "endereco",
    "dados_bancarios",
)

ROTULOS_CORBAN = {
    "nome": "Nome",
    "cpf": "CPF",
    "nascimento": "Data de nascimento",
    "nb_matricula": "NB ou matrícula",
    "especie": "Espécie do benefício",
    "endereco": "Endereço",
    "dados_bancarios": "Dados bancários",
}


def normalizar_dados_corban(dados: dict[str, Any] | None) -> dict[str, str]:
    """Converte o payload recebido do Corban nos campos cadastrais do CRM.

    A extensão envia o NB como ``nb`` e não envia telefone. O CPF e a matrícula
    são normalizados para permitir comparação com o cadastro e a proposta.
    """
    item = dados or {}
    origem = {
        "nome": item.get("nome"),
        "cpf": item.get("cpf"),
        "nascimento": item.get("nascimento"),
        "nb_matricula": item.get("nb_matricula") or item.get("nb"),
        "especie": item.get("especie"),
        "endereco": item.get("endereco"),
        "dados_bancarios": item.get("dados_bancarios"),
    }
    normalizado: dict[str, str] = {}
    for campo in CAMPOS_CORBAN:
        valor = limpar_texto(origem.get(campo))
        if not valor:
            continue
        if campo == "cpf":
            valor = formatar_cpf(valor)
        elif campo == "nb_matricula":
            valor = normalizar_matricula(valor)
        normalizado[campo] = valor
    return normalizado


def complementar_proposta_com_corban(
    proposta: dict[str, Any],
    corban: dict[str, Any] | None,
    cliente: dict[str, Any] | sqlite3.Row | None = None,
) -> dict[str, Any]:
    """Calcula os campos que podem ser preenchidos com a base do Corban.

    Prioridade: cadastro do cliente > dados já preenchidos (extrato/proposta) >
    Corban. O Corban só preenche campos vazios na proposta e sem informação no
    cadastro, nunca sobrescrevendo dados existentes. O CPF é o identificador
    principal; se as fontes divergirem, os dados do Corban são descartados.
    """
    dados_corban = normalizar_dados_corban(corban)
    if not dados_corban:
        return {
            "encontrado": False,
            "campos": {},
            "preenchidos": [],
            "ignorados": [],
            "mensagem": "Nenhum dado adicional foi encontrado na base do Corban. Os dados atuais foram mantidos.",
        }

    cadastro = dict(cliente) if cliente else {}

    cpfs = {
        formatar_cpf(limpar_texto(proposta.get("cpf"))),
        dados_corban.get("cpf", ""),
        formatar_cpf(limpar_texto(cadastro.get("cpf"))),
    }
    cpfs.discard("")
    if len(cpfs) > 1:
        return {
            "encontrado": False,
            "campos": {},
            "preenchidos": [],
            "ignorados": [],
            "mensagem": "O CPF recebido do Corban não corresponde ao cliente desta proposta. Nada foi alterado.",
        }

    campos: dict[str, str] = {}
    preenchidos: list[str] = []
    ignorados: list[str] = []
    for campo in CAMPOS_CORBAN:
        valor = dados_corban.get(campo, "")
        if not valor:
            continue
        if limpar_texto(proposta.get(campo)):
            # O extrato ou a edição manual já preencheu este campo.
            ignorados.append(campo)
            continue
        if limpar_texto(cadastro.get(campo)):
            # O cadastro do cliente já possui este dado e deve ser preservado.
            ignorados.append(campo)
            continue
        campos[campo] = valor
        preenchidos.append(campo)

    if not preenchidos:
        return {
            "encontrado": True,
            "campos": {},
            "preenchidos": [],
            "ignorados": ignorados,
            "mensagem": "Os dados do Corban não acrescentaram nada: os campos já estavam preenchidos pelo extrato ou pelo cadastro do cliente.",
        }

    rotulos = ", ".join(ROTULOS_CORBAN.get(campo, campo) for campo in preenchidos)
    return {
        "encontrado": True,
        "campos": campos,
        "preenchidos": preenchidos,
        "ignorados": ignorados,
        "mensagem": f"{len(preenchidos)} campo(s) complementado(s) com a base do Corban: {rotulos}.",
    }


def buscar_cadastro_cliente_para_corban(cpf: Any, nb_matricula: Any) -> sqlite3.Row | None:
    """Localiza o cadastro do cliente para não sobrescrever dados existentes.

    A busca usa CPF + matrícula (a mesma chave do cadastro do CRM); quando uma
    das chaves não está disponível, usa apenas a que existe.
    """
    cpf = formatar_cpf(limpar_texto(cpf))
    nb = normalizar_matricula(nb_matricula)
    colunas = "nome, cpf, nascimento, nb_matricula, especie, endereco, dados_bancarios"
    db = get_db()
    if cpf and nb:
        return db.execute(
            f"""
            SELECT {colunas}
            FROM clientes
            WHERE cpf = ? AND NORMALIZAR_MATRICULA(nb_matricula) = ?
            ORDER BY data_atualizacao DESC, id DESC
            LIMIT 1
            """,
            (cpf, nb),
        ).fetchone()
    if nb:
        return db.execute(
            f"""
            SELECT {colunas}
            FROM clientes
            WHERE NORMALIZAR_MATRICULA(nb_matricula) = ?
            ORDER BY data_atualizacao DESC, id DESC
            LIMIT 1
            """,
            (nb,),
        ).fetchone()
    if cpf:
        return db.execute(
            f"""
            SELECT {colunas}
            FROM clientes
            WHERE cpf = ?
            ORDER BY data_atualizacao DESC, id DESC
            LIMIT 1
            """,
            (cpf,),
        ).fetchone()
    return None


def salvar_cliente_dos_dados(dados: dict[str, Any] | sqlite3.Row) -> int | None:
    """Cria ou atualiza o cadastro do cliente a partir dos dados da proposta.

    O benefício bloqueado continua nas propostas, mas é sincronizado entre todas
    as propostas do mesmo NB/Matrícula. A chave do cliente é CPF + NB/Matrícula.
    """
    item = dict(dados)
    nome = limpar_texto(item.get("nome"))
    cpf, nb = chave_cliente(item.get("cpf"), item.get("nb_matricula"))
    if not nome or not cpf:
        return None

    agora = agora_iso()
    db = get_db()
    existente = db.execute(
        "SELECT id FROM clientes WHERE cpf = ? AND NORMALIZAR_MATRICULA(nb_matricula) = ? LIMIT 1",
        (cpf, nb),
    ).fetchone()
    if existente:
        db.execute(
            """
            UPDATE clientes SET
                nome = ?,
                nascimento = COALESCE(NULLIF(?, ''), nascimento),
                especie = COALESCE(NULLIF(?, ''), especie),
                telefone = ?,
                tipo_cliente = ?,
                endereco = ?,
                dados_bancarios = ?,
                data_atualizacao = ?
            WHERE id = ?
            """,
            (
                nome,
                limpar_texto(item.get("nascimento")),
                limpar_texto(item.get("especie")),
                limpar_texto(item.get("telefone")),
                limpar_texto(item.get("tipo_cliente")),
                limpar_texto(item.get("endereco")),
                limpar_texto(item.get("dados_bancarios")),
                agora,
                existente["id"],
            ),
        )
        return int(existente["id"])

    cursor = db.execute(
        """
        INSERT INTO clientes (
            nome, cpf, nascimento, nb_matricula, especie, telefone, tipo_cliente,
            endereco, dados_bancarios, data_criacao, data_atualizacao
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            nome, cpf,
            limpar_texto(item.get("nascimento")),
            nb,
            limpar_texto(item.get("especie")),
            limpar_texto(item.get("telefone")),
            limpar_texto(item.get("tipo_cliente")),
            limpar_texto(item.get("endereco")),
            limpar_texto(item.get("dados_bancarios")),
            agora, agora,
        ),
    )
    return int(cursor.lastrowid)


def sincronizar_dados_cadastrais_nas_propostas(
    cliente_id: int | None,
    dados: dict[str, Any] | sqlite3.Row,
    atualizado_em: str | None = None,
) -> int:
    """Mantém os dados compartilhados do cliente iguais em todas as propostas.

    A edição de uma proposta também pode alterar o cadastro compartilhado. Sem
    esta etapa, propostas antigas do mesmo cliente permanecem com os valores
    anteriores e acabam reapresentando dados bancários desatualizados.
    """
    if not cliente_id:
        return 0

    db = get_db()
    cliente = db.execute(
        """
        SELECT nome, cpf, nascimento, nb_matricula, especie, telefone,
               tipo_cliente, endereco, dados_bancarios
        FROM clientes
        WHERE id = ?
        """,
        (cliente_id,),
    ).fetchone()
    if not cliente:
        return 0

    # O cadastro é a fonte canônica dos dados compartilhados. Isso evita que
    # uma proposta antiga, com algum campo vazio, apague um valor já salvo.
    item = dict(cliente)
    cpf, nb = chave_cliente(item.get("cpf"), item.get("nb_matricula"))
    agora = atualizado_em or agora_iso()
    resultado = db.execute(
        """
        UPDATE propostas
        SET cliente_id = ?,
            nome = ?,
            cpf = ?,
            nascimento = ?,
            nb_matricula = ?,
            especie = ?,
            telefone = ?,
            tipo_cliente = ?,
            endereco = ?,
            dados_bancarios = ?,
            data_atualizacao = ?
        WHERE cliente_id = ?
           OR (
                cpf = ?
                AND NORMALIZAR_MATRICULA(nb_matricula) = ?
           )
        """,
        (
            cliente_id,
            limpar_texto(item.get("nome")),
            limpar_texto(item.get("cpf")),
            limpar_texto(item.get("nascimento")),
            limpar_texto(item.get("nb_matricula")),
            limpar_texto(item.get("especie")),
            limpar_texto(item.get("telefone")),
            limpar_texto(item.get("tipo_cliente")),
            limpar_texto(item.get("endereco")),
            limpar_texto(item.get("dados_bancarios")),
            agora,
            cliente_id,
            cpf,
            nb,
        ),
    )
    return int(resultado.rowcount)


def migrar_clientes_a_partir_de_propostas() -> None:
    db = get_db()
    propostas = db.execute(
        """
        SELECT * FROM propostas
        WHERE COALESCE(TRIM(cpf), '') <> ''
          AND (cliente_id IS NULL OR cliente_id = '')
        ORDER BY id ASC
        """
    ).fetchall()
    alterou = False
    for proposta in propostas:
        cliente_id = salvar_cliente_dos_dados(proposta)
        if cliente_id:
            db.execute("UPDATE propostas SET cliente_id = ? WHERE id = ?", (cliente_id, proposta["id"]))
            alterou = True
    if alterou:
        db.commit()

def buscar_proposta(proposta_id: int) -> sqlite3.Row | None:
    return get_db().execute("SELECT * FROM propostas WHERE id = ?", (proposta_id,)).fetchone()


def normalizar_numero_proposta(valor: Any) -> str:
    return limpar_texto(valor).upper()


def beneficio_bloqueado_global(nb_matricula: Any, padrao: Any = "NÃO") -> str:
    """Consulta o bloqueio compartilhado por todas as propostas do benefício."""
    beneficio = normalizar_matricula(nb_matricula)
    if not beneficio:
        return normalizar_bloqueado(padrao)

    registros = get_db().execute(
        """
        SELECT beneficio_bloqueado
        FROM propostas
        WHERE NORMALIZAR_MATRICULA(nb_matricula) = ?
        ORDER BY data_atualizacao DESC, id DESC
        """,
        (beneficio,),
    ).fetchall()
    if any(normalizar_bloqueado(row["beneficio_bloqueado"]) == "SIM" for row in registros):
        return "SIM"
    if registros:
        return normalizar_bloqueado(registros[0]["beneficio_bloqueado"])
    return normalizar_bloqueado(padrao)


def sincronizar_beneficio_bloqueado(
    nb_matricula: Any,
    valor: Any,
    proposta_origem_id: int | None = None,
    atualizado_em: str | None = None,
) -> list[int]:
    """Propaga o bloqueio para todas as propostas que usam o mesmo benefício."""
    beneficio = normalizar_matricula(nb_matricula)
    if not beneficio:
        return []

    bloqueado = normalizar_bloqueado(valor)
    db = get_db()
    propostas = db.execute(
        """
        SELECT id, status, beneficio_bloqueado
        FROM propostas
        WHERE NORMALIZAR_MATRICULA(nb_matricula) = ?
        """,
        (beneficio,),
    ).fetchall()
    alteradas = [
        proposta
        for proposta in propostas
        if normalizar_bloqueado(proposta["beneficio_bloqueado"]) != bloqueado
    ]
    if not alteradas:
        return []

    ids = [proposta["id"] for proposta in alteradas]
    placeholders = ",".join("?" for _ in ids)
    momento = atualizado_em or agora_iso()
    db.execute(
        f"""
        UPDATE propostas
        SET beneficio_bloqueado = ?, data_atualizacao = ?
        WHERE id IN ({placeholders})
        """,
        (bloqueado, momento, *ids),
    )

    origem = f" a partir da proposta {proposta_origem_id}" if proposta_origem_id else ""
    observacao = f"Benefício bloqueado atualizado globalmente para {bloqueado}{origem}"
    db.executemany(
        """
        INSERT INTO historico (proposta_id, data_hora, status_anterior, status_novo, observacao)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (proposta["id"], momento, proposta["status"], proposta["status"], observacao)
            for proposta in alteradas
        ],
    )
    return ids


def buscar_propostas_vinculadas(proposta: sqlite3.Row | dict[str, Any]) -> list[sqlite3.Row]:
    """Busca somente o par válido de Port com Refin/Refin vinculado.

    O CPF e um número de proposta isolado nunca criam vínculo. A relação exige
    uma Portabilidade com Refinanciamento e o Refinanciamento que referencia
    explicitamente o número da portabilidade ou é referenciado por ela.
    """
    if not (produto_eh_portabilidade_com_refin(proposta) or proposta_eh_refin_vinculado(proposta)):
        return []

    dados = dict(proposta)
    if produto_eh_portabilidade_com_refin(proposta):
        por_id = get_db().execute(
            "SELECT * FROM propostas WHERE portabilidade_id = ? ORDER BY data_criacao ASC, id ASC",
            (proposta["id"],),
        ).fetchall()
        if por_id:
            return [row for row in por_id if propostas_formam_par_port_refin(proposta, row)]
    elif dados.get("portabilidade_id"):
        origem = get_db().execute(
            "SELECT * FROM propostas WHERE id = ?",
            (dados["portabilidade_id"],),
        ).fetchone()
        return [origem] if origem and propostas_formam_par_port_refin(proposta, origem) else []

    numeros = {
        normalizar_numero_proposta(dados.get("numero_proposta")),
        normalizar_numero_proposta(dados.get("numero_port_vinculada")),
        normalizar_numero_proposta(dados.get("numero_refin_vinculada")),
    }
    numeros.discard("")
    if not numeros:
        return []

    placeholders = ",".join("?" for _ in numeros)
    numeros_ordenados = sorted(numeros)
    candidatas = get_db().execute(
        f"""
        SELECT * FROM propostas
        WHERE id <> ?
          AND (
                UPPER(TRIM(COALESCE(numero_proposta, ''))) IN ({placeholders})
             OR UPPER(TRIM(COALESCE(numero_port_vinculada, ''))) IN ({placeholders})
             OR UPPER(TRIM(COALESCE(numero_refin_vinculada, ''))) IN ({placeholders})
          )
        ORDER BY data_criacao ASC, id ASC
        """,
        [proposta["id"], *numeros_ordenados, *numeros_ordenados, *numeros_ordenados],
    ).fetchall()
    return [
        candidata
        for candidata in candidatas
        if propostas_formam_par_port_refin(proposta, candidata)
    ]


def buscar_portabilidade_origem_refin(proposta: sqlite3.Row) -> sqlite3.Row | None:
    """Localiza a portabilidade exata que originou um refin vinculado."""
    if not proposta_eh_refin_vinculado(proposta):
        return None

    dados = dict(proposta)
    if dados.get("portabilidade_id"):
        origem = get_db().execute(
            "SELECT * FROM propostas WHERE id = ?",
            (dados["portabilidade_id"],),
        ).fetchone()
        if origem and produto_eh_portabilidade_com_refin(origem):
            return origem

    numero_port = normalizar_numero_proposta(proposta["numero_port_vinculada"])
    if not numero_port:
        return None

    candidatas = get_db().execute(
        """
        SELECT *
        FROM propostas
        WHERE id <> ?
          AND UPPER(TRIM(COALESCE(numero_proposta, ''))) = ?
        ORDER BY id DESC
        """,
        (proposta["id"], numero_port),
    ).fetchall()
    return next((row for row in candidatas if produto_eh_portabilidade_com_refin(row)), None)


def montar_anuencia_refin(
    refin: sqlite3.Row | dict[str, Any],
    portabilidade: sqlite3.Row | dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Monta a anuência usando dados do refin e da portabilidade que o originou."""
    if not portabilidade:
        return None

    nome = limpar_texto(refin["nome"] or portabilidade["nome"]).upper()
    cpf = formatar_cpf(limpar_texto(refin["cpf"] or portabilidade["cpf"]))
    banco_atual = limpar_texto(portabilidade["banco_atual"])
    banco_digitado = limpar_texto(portabilidade["banco_digitado"])
    parcela = float(portabilidade["parcela_atual"] or 0)
    troco = float(refin["troco"] or 0)
    prazo = 108
    banco_digitado_normalizado = remover_acentos(banco_digitado).upper()
    if banco_digitado_normalizado in {"QUALI", "QUALIBANKING", "QI", "QI SCD"}:
        banco_destino_mensagem = "Qualibanking/QI SCD"
        banco_cabecalho = "QUALIBANKING"
    else:
        banco_destino_mensagem = banco_digitado
        banco_cabecalho = banco_digitado.upper() if banco_digitado else "BANCO DESTINO NÃO INFORMADO"

    campos = {
        "nome": nome,
        "cpf": cpf,
        "banco_atual": banco_atual,
        "banco_digitado": banco_digitado,
        "banco_destino_mensagem": banco_destino_mensagem,
        "parcela": parcela,
        "troco": troco,
        "prazo": prazo,
        "portabilidade_id": portabilidade["id"],
        "portabilidade_numero": portabilidade["numero_proposta"],
        "refinanciamento_id": refin["id"],
        "refinanciamento_numero": refin["numero_proposta"],
    }
    faltantes = []
    for chave, rotulo in (
        ("nome", "nome"),
        ("cpf", "CPF"),
        ("banco_atual", "banco atual"),
        ("banco_digitado", "banco digitado"),
    ):
        if not campos[chave]:
            faltantes.append(rotulo)
    if parcela <= 0:
        faltantes.append("parcela da portabilidade")
    if troco <= 0:
        faltantes.append("troco do refinanciamento")

    texto = f"""BANCO {banco_cabecalho} (PORT COM REFIN)
Port + Refin
Sr. (a) {nome}, CPF: {cpf}, sou a Poliana, supervisora comercial da Empresa Facilita Brasil Oficial - CNPJ 27.187.527/0001-23.
O motivo do contato é para confirmar a Port + Refin, parcela ativa de {br_moeda(parcela)} do Banco {banco_atual} para o {banco_destino_mensagem}. Valor do troco aproximado de {br_moeda(troco)} no prazo de {prazo} meses.
O saldo devedor é uma estimativa aproximada e a proposta inicial ofertada poderá sofrer alterações mediante o saldo devedor real enviado por sua instituição financeira atual credora (banco originador).
Lembrando que essa operação é gratuita e a empresa não solicita nenhum valor de pagamento ou comissão (via Pix, depósito bancário ou boleto) para realização desta portabilidade.
O (a) sr. (a) confirma o envio da documentação e autoriza o andamento da proposta?
1 - SIM
2 - NÃO"""
    return {**campos, "texto": texto, "faltantes": faltantes}


def produto_eh_portabilidade_com_refin(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    """Retorna True somente para a operação que exige um refin vinculado."""
    try:
        produto = proposta["produto"]
    except (KeyError, IndexError, TypeError):
        produto = ""
    return remover_acentos(limpar_texto(produto)).casefold() == "portabilidade com refinanciamento"


def proposta_eh_refin_vinculado(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    """Identifica o refin criado a partir de uma Portabilidade com Refinanciamento."""
    try:
        dados = dict(proposta)
    except (TypeError, ValueError):
        dados = {}
    return (
        remover_acentos(limpar_texto(dados.get("produto"))).casefold() == "refinanciamento"
        and bool(dados.get("portabilidade_id") or limpar_texto(dados.get("numero_port_vinculada")))
    )


def propostas_formam_par_port_refin(
    primeira: sqlite3.Row | dict[str, Any],
    segunda: sqlite3.Row | dict[str, Any],
) -> bool:
    """Confirma o vínculo específico entre Port com Refin e seu Refin vinculado."""
    if produto_eh_portabilidade_com_refin(primeira) and proposta_eh_refin_vinculado(segunda):
        port, refin = dict(primeira), dict(segunda)
    elif produto_eh_portabilidade_com_refin(segunda) and proposta_eh_refin_vinculado(primeira):
        port, refin = dict(segunda), dict(primeira)
    else:
        return False

    numero_port = normalizar_numero_proposta(port.get("numero_proposta"))
    numero_refin = normalizar_numero_proposta(refin.get("numero_proposta"))
    return bool(
        (refin.get("portabilidade_id") and refin.get("portabilidade_id") == port.get("id"))
        or
        (
            numero_port
            and normalizar_numero_proposta(refin.get("numero_port_vinculada")) == numero_port
        )
        or (
            numero_refin
            and normalizar_numero_proposta(port.get("numero_refin_vinculada")) == numero_refin
        )
    )


def proposta_esta_encerrada(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    """Reconhece também os rótulos antigos de encerramento ainda existentes."""
    try:
        status = proposta["status"]
    except (KeyError, IndexError, TypeError):
        status = ""
    return limpar_texto(status) in STATUS_ENCERRADOS_COMPATIVEIS


def refins_ativos_vinculados(
    port: sqlite3.Row | dict[str, Any],
    todas_propostas: list[sqlite3.Row],
) -> list[sqlite3.Row]:
    """Retorna comissões vinculadas que seguem ativas após o encerramento da Port."""
    if not produto_eh_portabilidade_com_refin(port):
        return []
    return [
        proposta
        for proposta in todas_propostas
        if proposta_eh_refin_vinculado(proposta)
        and not proposta_esta_encerrada(proposta)
        and propostas_formam_par_port_refin(port, proposta)
    ]


def propostas_como_operacoes(
    propostas: list[sqlite3.Row],
    todas_propostas: list[sqlite3.Row],
) -> list[sqlite3.Row]:
    """Conta cada Port + Refin válida uma vez, usando a Port como operação."""
    ports = [proposta for proposta in todas_propostas if produto_eh_portabilidade_com_refin(proposta)]
    ids_refins_vinculados = {
        proposta["id"]
        for proposta in propostas
        if proposta_eh_refin_vinculado(proposta)
        and any(propostas_formam_par_port_refin(port, proposta) for port in ports)
    }
    return [proposta for proposta in propostas if proposta["id"] not in ids_refins_vinculados]


def agrupar_bancos_origem_encerradas(
    pagas: list[sqlite3.Row],
    perdidas: list[sqlite3.Row],
) -> dict[str, list[dict[str, Any]]]:
    """Agrupa operações pagas e perdidas em listas separadas por banco de origem."""
    contagens: dict[str, dict[str, int]] = {}
    for chave, propostas in (("pagas", pagas), ("reprovadas", perdidas)):
        for proposta in propostas:
            banco = limpar_texto(proposta["banco_atual"]) or "Não informado"
            if banco not in contagens:
                contagens[banco] = {"pagas": 0, "reprovadas": 0}
            contagens[banco][chave] += 1

    resultado: dict[str, list[dict[str, Any]]] = {}
    for chave in ("pagas", "reprovadas"):
        bancos = sorted(
            ((banco, valores[chave]) for banco, valores in contagens.items() if valores[chave] > 0),
            key=lambda item: (-item[1], item[0].casefold()),
        )
        maior = max((qtd for _, qtd in bancos), default=1)
        resultado[chave] = [
            {"nome": banco, "qtd": qtd, "percentual": round(qtd / maior * 100, 1)}
            for banco, qtd in bancos
        ]
    return resultado


def registros_financeiros_pagos(
    pagas: list[sqlite3.Row],
    todas_propostas: list[sqlite3.Row],
) -> list[sqlite3.Row | dict[str, Any]]:
    """Inclui o refin ativo na comissão paga, herdando a situação financeira da Port."""
    registros: list[sqlite3.Row | dict[str, Any]] = list(pagas)
    ids_incluidos = {proposta["id"] for proposta in pagas}
    for port in pagas:
        for refin in refins_ativos_vinculados(port, todas_propostas):
            if refin["id"] in ids_incluidos:
                continue
            dados_refin = dict(refin)
            dados_refin["valor_caiu_promotora"] = port["valor_caiu_promotora"]
            dados_refin["valor_sacado"] = port["valor_sacado"]
            registros.append(dados_refin)
            ids_incluidos.add(refin["id"])
    return registros


def buscar_vinculadas_para_verificacao(proposta: sqlite3.Row) -> list[sqlite3.Row]:
    """Retorna somente o par Port com Refin/Refin que compartilha verificação."""
    if not (produto_eh_portabilidade_com_refin(proposta) or proposta_eh_refin_vinculado(proposta)):
        return []
    return [
        vinculada
        for vinculada in buscar_propostas_vinculadas(proposta)
        if propostas_formam_par_port_refin(proposta, vinculada)
    ]


def incrementar_numero_proposta(valor: Any) -> str:
    """Gera o número do refin como número da port + 1.

    Mantém zeros à esquerda quando o número é totalmente numérico.
    Para formatos com prefixo, incrementa os dígitos finais.
    """
    texto = limpar_texto(valor)
    if not texto:
        return ""
    if texto.isdigit():
        return str(int(texto) + 1).zfill(len(texto))

    match = re.search(r"(\d+)$", texto)
    if not match:
        return ""
    inicio, fim = match.span(1)
    numero = match.group(1)
    incrementado = str(int(numero) + 1).zfill(len(numero))
    return f"{texto[:inicio]}{incrementado}{texto[fim:]}"


def pode_criar_refin_vinculado(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    """Exibe o botão apenas em portabilidades com refinanciamento."""
    try:
        numero = proposta["numero_proposta"]
    except (KeyError, IndexError, TypeError):
        numero = ""
    return produto_eh_portabilidade_com_refin(proposta) and bool(incrementar_numero_proposta(numero))


def sincronizar_refin_da_portabilidade(
    proposta_id: int,
    dados: dict[str, Any],
    atualizado_em: str,
) -> tuple[int | None, bool, str | None]:
    """Cria ou atualiza o Refin financeiro sem expor controles de vínculo na tela."""
    if not produto_eh_portabilidade_com_refin(dados):
        return None, False, None

    db = get_db()
    port = db.execute("SELECT * FROM propostas WHERE id = ?", (proposta_id,)).fetchone()
    if not port:
        return None, False, None

    refin = db.execute(
        "SELECT * FROM propostas WHERE portabilidade_id = ? ORDER BY id ASC LIMIT 1",
        (proposta_id,),
    ).fetchone()
    if not refin:
        refin = next(
            (
                vinculada
                for vinculada in buscar_propostas_vinculadas(port)
                if proposta_eh_refin_vinculado(vinculada)
            ),
            None,
        )

    numero_port = limpar_texto(dados.get("numero_proposta"))
    numero_refin = (
        limpar_texto(dados.get("refin_numero_proposta"))
        or (limpar_texto(refin["numero_proposta"]) if refin else "")
        or incrementar_numero_proposta(numero_port)
    )
    banco_refin = limpar_texto(dados.get("banco_digitado")) or limpar_texto(dados.get("banco_atual"))

    if refin:
        status_refin = refin["status"]
        db.execute(
            """
            UPDATE propostas SET
                cliente_id = ?, nome = ?, cpf = ?, nascimento = ?, nb_matricula = ?, especie = ?,
                numero_proposta = ?, numero_port_vinculada = ?, portabilidade_id = ?, tipo_cliente = ?,
                banco_digitado = ?, promotora = ?, beneficio_bloqueado = ?, troco = ?,
                comissao_percentual = ?, comissao = ?, telefone = ?, endereco = ?, dados_bancarios = ?,
                data_atualizacao = ?
            WHERE id = ?
            """,
            (
                port["cliente_id"], dados["nome"], dados["cpf"], dados["nascimento"], dados["nb_matricula"], dados["especie"],
                numero_refin, numero_port, proposta_id, dados["tipo_cliente"], banco_refin, dados["promotora"],
                dados["beneficio_bloqueado"], dados["refin_troco"], dados["refin_comissao_percentual"],
                dados["refin_comissao"], dados["telefone"], dados["endereco"], dados["dados_bancarios"],
                atualizado_em, refin["id"],
            ),
        )
        refin_id = refin["id"]
        criado = False
    else:
        status_refin = "Refin da Port" if status_valido("Refin da Port") else status_padrao()
        cursor = db.execute(
            """
            INSERT INTO propostas (
                cliente_id, nome, cpf, nascimento, nb_matricula, especie, numero_proposta,
                numero_port_vinculada, numero_refin_vinculada, portabilidade_id, tipo_cliente,
                banco_atual, banco_destino, banco_digitado, produto, promotora, beneficio_bloqueado,
                valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela,
                troco, comissao_percentual, comissao, margem_apos, status, responsavel, telefone,
                endereco, dados_bancarios, data_criacao, data_atualizacao, data_encerramento,
                proxima_acao, data_retorno, observacoes
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                port["cliente_id"], dados["nome"], dados["cpf"], dados["nascimento"], dados["nb_matricula"], dados["especie"], numero_refin,
                numero_port, "", proposta_id, dados["tipo_cliente"], "", "", banco_refin, "Refinanciamento",
                dados["promotora"], dados["beneficio_bloqueado"], "NÃO", "NÃO", hoje_iso(), 0, 0,
                dados["refin_troco"], dados["refin_comissao_percentual"], dados["refin_comissao"], "",
                status_refin, dados["responsavel"], dados["telefone"], dados["endereco"], dados["dados_bancarios"],
                atualizado_em, atualizado_em, None, "", dados["data_retorno"], "",
            ),
        )
        refin_id = cursor.lastrowid
        criado = True

    db.execute(
        "UPDATE propostas SET numero_refin_vinculada = ?, data_atualizacao = ? WHERE id = ?",
        (numero_refin, atualizado_em, proposta_id),
    )
    return refin_id, criado, status_refin


def agrupar_cards_funil(
    propostas: list[sqlite3.Row],
    status_visiveis: list[str],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Une visualmente Port + Refin sem fundir os registros financeiros."""
    registros = list(propostas)
    refin_por_port: dict[int, sqlite3.Row] = {}
    refins_agrupados: set[int] = set()

    # Indexa os possíveis vínculos uma vez. A versão anterior percorria todas
    # as propostas para cada Port + Refin e repetia milhares de normalizações.
    posicao = {registro["id"]: indice for indice, registro in enumerate(registros)}
    dados_normalizados: dict[int, dict[str, Any]] = {}
    refins_por_portabilidade_id: dict[int, list[sqlite3.Row]] = {}
    refins_por_numero_port: dict[str, list[sqlite3.Row]] = {}
    refins_por_numero: dict[str, list[sqlite3.Row]] = {}

    for registro in registros:
        registro_id = registro["id"]
        normalizados = {
            "produto": remover_acentos(limpar_texto(registro["produto"])).casefold(),
            "numero": normalizar_numero_proposta(registro["numero_proposta"]),
            "numero_port": normalizar_numero_proposta(registro["numero_port_vinculada"]),
            "numero_refin": normalizar_numero_proposta(registro["numero_refin_vinculada"]),
        }
        dados_normalizados[registro_id] = normalizados
        if normalizados["produto"] != "refinanciamento" or not (
            registro["portabilidade_id"] or normalizados["numero_port"]
        ):
            continue
        if registro["portabilidade_id"]:
            refins_por_portabilidade_id.setdefault(registro["portabilidade_id"], []).append(registro)
        if normalizados["numero_port"]:
            refins_por_numero_port.setdefault(normalizados["numero_port"], []).append(registro)
        if normalizados["numero"]:
            refins_por_numero.setdefault(normalizados["numero"], []).append(registro)

    for port in registros:
        port_id = port["id"]
        normalizados_port = dados_normalizados[port_id]
        if normalizados_port["produto"] != "portabilidade com refinanciamento":
            continue

        candidatas_por_id: dict[int, sqlite3.Row] = {}
        for refin in refins_por_portabilidade_id.get(port_id, []):
            candidatas_por_id[refin["id"]] = refin
        for refin in refins_por_numero_port.get(normalizados_port["numero"], []):
            candidatas_por_id[refin["id"]] = refin
        for refin in refins_por_numero.get(normalizados_port["numero_refin"], []):
            candidatas_por_id[refin["id"]] = refin

        candidatas = sorted(
            (refin for refin in candidatas_por_id.values() if refin["id"] not in refins_agrupados),
            key=lambda refin: posicao[refin["id"]],
        )
        if not candidatas:
            continue

        numero_refin = normalizados_port["numero_refin"]
        refin = next(
            (
                candidata
                for candidata in candidatas
                if numero_refin
                and dados_normalizados[candidata["id"]]["numero"] == numero_refin
            ),
            candidatas[0],
        )
        refin_por_port[port["id"]] = refin
        refins_agrupados.add(refin["id"])

    por_status: dict[str, list[dict[str, Any]]] = {status: [] for status in status_visiveis}
    for proposta in registros:
        if proposta["id"] in refins_agrupados:
            continue
        # Um Refinanciamento vinculado não é uma operação avulsa no Funil.
        # Isso também vale quando a Portabilidade já foi para Encerradas e,
        # portanto, não terá um cartão na coluna ativa para agrupá-lo.
        if proposta_eh_refin_vinculado(proposta) and any(
            propostas_formam_par_port_refin(port, proposta)
            for port in registros
            if produto_eh_portabilidade_com_refin(port)
        ):
            continue
        if proposta["status"] not in por_status:
            continue

        card = dict(proposta)
        refin = refin_por_port.get(proposta["id"])
        card["port_refin_unificado"] = bool(refin)
        card["refin_vinculado"] = dict(refin) if refin else None
        card["valor_portabilidade"] = float(proposta["troco"] or 0)
        card["troco_refinanciamento"] = float(refin["troco"] or 0) if refin else 0.0
        card["comissao_total"] = float(proposta["comissao"] or 0) + (
            float(refin["comissao"] or 0) if refin else 0.0
        )
        card["previsao_saldo"] = proposta["data_retorno"] or (refin["data_retorno"] if refin else "")
        por_status.setdefault(proposta["status"], []).append(card)

    totais_status = {
        status: {
            "qtd": len(itens),
            "comissao": sum(float(item["comissao_total"] or 0) for item in itens),
        }
        for status, itens in por_status.items()
    }
    return por_status, totais_status


def produto_tem_campos_portabilidade(produto: Any) -> bool:
    return remover_acentos(limpar_texto(produto)).casefold() in {
        "portabilidade",
        "portabilidade com refinanciamento",
    }


def produto_tem_campos_vinculo(produto: Any) -> bool:
    return remover_acentos(limpar_texto(produto)).casefold() == "portabilidade com refinanciamento"



def filtros_sql() -> tuple[str, list[Any], dict[str, str]]:
    def data_do_filtro(valor: Any) -> str:
        data_iso = parse_data_iso(valor)
        try:
            return datetime.strptime(data_iso, "%Y-%m-%d").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return ""

    filtros = {
        "nome": limpar_texto(request.args.get("nome")),
        "cpf": limpar_texto(request.args.get("cpf")),
        "mes": limpar_texto(request.args.get("mes")),
        "data_inicio": data_do_filtro(request.args.get("data_inicio")),
        "data_fim": data_do_filtro(request.args.get("data_fim")),
        "status": limpar_texto(request.args.get("status")),
        "banco_atual": limpar_texto(request.args.get("banco_atual")),
        "banco_digitado": limpar_texto(request.args.get("banco_digitado")),
        "tipo_cliente": limpar_texto(request.args.get("tipo_cliente")),
        "produto": limpar_texto(request.args.get("produto")),
        "promotora": limpar_texto(request.args.get("promotora")),
        "beneficio_bloqueado": limpar_texto(request.args.get("beneficio_bloqueado")),
        "valor_caiu_promotora": limpar_texto(request.args.get("valor_caiu_promotora")),
        "valor_sacado": limpar_texto(request.args.get("valor_sacado")),
    }

    where = []
    params: list[Any] = []
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    if parametros_vendedora:
        where.append(filtro_vendedora)
        params.extend(parametros_vendedora)
    if filtros["nome"]:
        where.append("nome LIKE ?")
        params.append(f"%{filtros['nome']}%")
    if filtros["cpf"]:
        where.append("cpf LIKE ?")
        params.append(f"%{filtros['cpf']}%")
    # O período personalizado substitui o filtro mensal quando os dois forem
    # recebidos, evitando que uma exportação de mais de um mês seja truncada.
    if filtros["data_inicio"]:
        where.append("substr(data_criacao, 1, 10) >= ?")
        params.append(filtros["data_inicio"])
    if filtros["data_fim"]:
        where.append("substr(data_criacao, 1, 10) <= ?")
        params.append(filtros["data_fim"])
    if filtros["mes"] and not (filtros["data_inicio"] or filtros["data_fim"]):
        where.append("substr(data_criacao, 1, 7) = ?")
        params.append(filtros["mes"])
    if filtros["status"]:
        where.append("status = ?")
        params.append(filtros["status"])
    if filtros["banco_atual"]:
        where.append("banco_atual LIKE ?")
        params.append(f"%{filtros['banco_atual']}%")
    if filtros["banco_digitado"]:
        where.append("COALESCE(banco_digitado, '') LIKE ?")
        params.append(f"%{filtros['banco_digitado']}%")
    if filtros["tipo_cliente"]:
        where.append("tipo_cliente = ?")
        params.append(filtros["tipo_cliente"])
    if filtros["produto"]:
        where.append("produto = ?")
        params.append(filtros["produto"])
    if filtros["promotora"]:
        where.append("promotora LIKE ?")
        params.append(f"%{filtros['promotora']}%")
    if filtros["beneficio_bloqueado"]:
        where.append("beneficio_bloqueado = ?")
        params.append(filtros["beneficio_bloqueado"])
    if filtros["valor_caiu_promotora"]:
        where.append("COALESCE(valor_caiu_promotora, 'NÃO') = ?")
        params.append(filtros["valor_caiu_promotora"])
    if filtros["valor_sacado"]:
        where.append("COALESCE(valor_sacado, 'NÃO') = ?")
        params.append(filtros["valor_sacado"])

    sql = " WHERE " + " AND ".join(where) if where else ""
    return sql, params, filtros


def carregar_modelos() -> dict[str, str]:
    try:
        db = get_db()
        # Garante a tabela para casos em que a função seja chamada antes do before_request.
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS modelos_mensagens (
                nome TEXT PRIMARY KEY,
                texto TEXT NOT NULL,
                ordem INTEGER NOT NULL DEFAULT 0,
                data_atualizacao TEXT
            )
            """
        )
        sincronizar_modelos_banco(db)
        db.commit()
        rows = db.execute("SELECT nome, texto FROM modelos_mensagens ORDER BY ordem, nome").fetchall()
        return {row["nome"]: row["texto"] for row in rows}
    except RuntimeError:
        # Fallback para execução fora do contexto Flask.
        return carregar_modelos_arquivo()



def exportar_modelos_para_json() -> None:
    """Mantém o arquivo JSON como backup legível dos modelos salvos no banco."""
    try:
        rows = get_db().execute("SELECT nome, texto FROM modelos_mensagens ORDER BY ordem, nome").fetchall()
        dados = {row["nome"]: row["texto"] for row in rows}
        DATA_DIR.mkdir(exist_ok=True)
        MODELOS_PATH.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        # O banco é a fonte principal. Falha no backup JSON não deve impedir o CRM.
        pass

def proposta_para_dict(row: sqlite3.Row) -> dict[str, str]:
    dados = dict(row)
    dados["parcela_atual"] = br_moeda(dados.get("parcela_atual"))
    dados["nova_parcela"] = br_moeda(dados.get("nova_parcela"))
    dados["troco"] = br_moeda(dados.get("troco"))
    dados["valor"] = dados["troco"]
    dados["comissao_percentual"] = br_percentual(dados.get("comissao_percentual"))
    dados["comissao"] = br_moeda(dados.get("comissao"))
    return {k: "" if v is None else str(v) for k, v in dados.items()}


def montar_mensagens(proposta: sqlite3.Row) -> dict[str, str]:
    modelos = carregar_modelos()
    dados = proposta_para_dict(proposta)
    mensagens = {}
    for nome, modelo in modelos.items():
        try:
            mensagens[nome] = modelo.format(**dados)
        except KeyError:
            mensagens[nome] = modelo
    return mensagens


def hoje_iso() -> str:
    return date.today().isoformat()


def verificado_hoje(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    try:
        valor = proposta["data_verificacao"]
    except (KeyError, IndexError, TypeError):
        valor = None
    return bool(valor and str(valor)[:10] == hoje_iso())


def status_verificacao_texto(proposta: sqlite3.Row | dict[str, Any]) -> str:
    return "Verificado hoje" if verificado_hoje(proposta) else "Não verificado hoje"


def rotulo_produto_card(produto: Any) -> str:
    texto = limpar_texto(produto)
    chave = remover_acentos(texto).casefold()
    rotulos = {
        "portabilidade": "PORTABILIDADE",
        "portabilidade com refinanciamento": "PORT + REFIN",
        "refinanciamento": "REFINANCIAMENTO",
        "novo": "NOVO",
        "cartao": "CARTÃO",
        "saque complementar": "SAQUE COMPLEMENTAR",
        "outro": "OUTRO",
    }
    return rotulos.get(chave, texto.upper())


@app.context_processor
def helpers() -> dict[str, Any]:
    notificacoes = carregar_notificacoes_importantes()
    total_nao_lidas = sum(1 for notificacao in notificacoes if not notificacao["lida"])
    alerta_agenda = agenda_alerta_info()
    return {
        "STATUS_LIST": nomes_status(FUNIL_PADRAO),
        "STATUS_VENDEDOR": nomes_status(FUNIL_PADRAO),
        "STATUS_ADMINISTRATIVO": nomes_status(FUNIL_PADRAO),
        "FUNIS": FUNIS,
        "FUNIL_PADRAO": FUNIL_PADRAO,
        "FUNIL_MARGEM": FUNIL_MARGEM,
        "PRODUTO_MARGEM_AUMENTO": PRODUTO_MARGEM_AUMENTO,
        "TIPOS_CLIENTE": TIPOS_CLIENTE,
        "PRODUTOS": PRODUTOS,
        "TAREFA_STATUS": TAREFA_STATUS,
        "TAREFA_PRIORIDADES": TAREFA_PRIORIDADES,
        "TAREFA_CATEGORIAS": TAREFA_CATEGORIAS,
        "vendedoras": listar_vendedoras(apenas_ativas=True),
        "vendedoras_formulario": listar_vendedoras(),
        "vendedora_atual": vendedora_atual_nome() or "todas",
        "br_moeda": br_moeda,
        "br_percentual": br_percentual,
        "br_data": br_data,
        "br_data_hora": br_data_hora,
        "mes_atual": mes_atual,
        "status_encerrado": status_encerrado,
        "banco_digitado_exibicao": banco_digitado_exibicao,
        "tamanho_arquivo": tamanho_arquivo,
        "hoje_iso": hoje_iso,
        "verificado_hoje": verificado_hoje,
        "status_verificacao_texto": status_verificacao_texto,
        "rotulo_produto_card": rotulo_produto_card,
        "pode_criar_refin_vinculado": pode_criar_refin_vinculado,
        "produto_tem_campos_portabilidade": produto_tem_campos_portabilidade,
        "produto_tem_campos_vinculo": produto_tem_campos_vinculo,
        "proposta_eh_refin_vinculado": proposta_eh_refin_vinculado,
        "incrementar_numero_proposta": incrementar_numero_proposta,
        "url_origem_atual": url_origem_atual,
        "url_retorno_padrao": url_retorno_padrao,
        "origem_eh_hoje": origem_eh_hoje,
        "notificacoes_importantes": notificacoes,
        "notificacoes_importantes_total": total_nao_lidas,
        "agenda_alerta_ativo": alerta_agenda["ativo"],
        "agenda_alerta_total": alerta_agenda["total"],
        "agenda_antecedencia_minutos": alerta_agenda["antecedencia_minutos"],
        "anexos_base_dir": str(pasta_base_anexos()),
    }


@app.route("/notificacoes/marcar-lidas", methods=["POST"])
def marcar_notificacoes_lidas():
    marcar_todas_notificacoes_lidas()
    destino = url_interna_segura(request.form.get("next") or request.referrer, "/propostas")
    return redirect(destino)


@app.route("/api/notificacoes")
def api_notificacoes():
    notificacoes = carregar_notificacoes_importantes()
    total_nao_lidas = sum(1 for notificacao in notificacoes if not notificacao["lida"])
    origem = url_interna_segura(request.args.get("origem"), "/propostas")
    return jsonify({
        "total": total_nao_lidas,
        "html": render_template(
            "_notificacoes_panel.html",
            notificacoes_importantes=notificacoes,
            notificacoes_importantes_total=total_nao_lidas,
            notificacoes_origem=origem,
        ),
    })



def normalizar_prazos_simulador_inss(enviados: Any) -> dict[str, dict[str, Any]]:
    normalizados = {}
    if not isinstance(enviados, dict):
        return normalizados

    for codigo, info in enviados.items():
        codigo_limpo = re.sub(r"[^a-zA-Z0-9_-]", "", str(codigo or ""))[:40]
        if not codigo_limpo or not isinstance(info, dict):
            continue
        label = limpar_texto(info.get("label"))[:80]
        if not label:
            continue
        try:
            coeficiente = float(info.get("coeficiente") or 0)
        except (TypeError, ValueError):
            continue
        if coeficiente <= 0 or coeficiente > 1:
            continue
        normalizados[codigo_limpo] = {
            "label": label,
            "coeficiente": coeficiente,
            "idade": limpar_texto(info.get("idade"))[:80],
        }
    return normalizados


def prazos_simulador_inss() -> dict[str, dict[str, Any]]:
    prazos = {codigo: dict(info) for codigo, info in INSS_NOVO_COEFICIENTES.items()}
    prazos_json = obter_configuracao(CONFIG_INSS_NOVO_COEFICIENTES, "")
    if not prazos_json:
        return prazos
    try:
        enviados = json.loads(prazos_json)
    except json.JSONDecodeError:
        return prazos
    prazos.update(normalizar_prazos_simulador_inss(enviados))
    return prazos


def dados_simulador_inss() -> dict[str, Any]:
    modo_simulacao = limpar_texto(request.form.get("modo_simulacao")) or "novo"
    if modo_simulacao not in {"novo", "port_refin"}:
        modo_simulacao = "novo"
    fonte_simulacao = limpar_texto(request.form.get("fonte_simulacao")) or "extrato"
    if fonte_simulacao not in {"extrato", "corban_manual"}:
        fonte_simulacao = "extrato"
    tipo_operacao = limpar_texto(request.form.get("tipo_operacao")) or "novo_valor"
    if tipo_operacao not in {"novo_valor", "novo_margem"}:
        tipo_operacao = "novo_valor"
    prazo = limpar_texto(request.form.get("prazo")) or INSS_PRAZO_PADRAO
    faixa_cartao = limpar_texto(request.form.get("faixa_cartao")) or "ate_74"
    valor_base = parse_moeda(request.form.get("valor_base"))
    margem = parse_moeda(request.form.get("margem"))
    deduzir_negativo = limpar_texto(request.form.get("deduzir_negativo")).lower()
    if deduzir_negativo not in {"sim", "nao"}:
        deduzir_negativo = "nao"
    mensagem_modelo = str(request.form.get("mensagem_modelo") or "").strip()
    if not mensagem_modelo:
        mensagem_modelo = INSS_PORT_REFIN_MENSAGEM_MODELO
    return {
        "nome": limpar_texto(request.form.get("nome")),
        "cpf": formatar_cpf(limpar_texto(request.form.get("cpf"))),
        "nascimento": limpar_texto(request.form.get("nascimento")),
        "telefone": limpar_texto(request.form.get("telefone")),
        "nb_matricula": normalizar_matricula(request.form.get("nb_matricula")),
        "especie": limpar_texto(request.form.get("especie")),
        "endereco": limpar_texto(request.form.get("endereco")),
        "dados_bancarios": limpar_texto(request.form.get("dados_bancarios")),
        "banco_digitado": limpar_texto(request.form.get("banco_digitado")),
        "promotora": limpar_texto(request.form.get("promotora")),
        "modo_simulacao": modo_simulacao,
        "fonte_simulacao": fonte_simulacao,
        "tipo_operacao": tipo_operacao,
        "prazo": prazo,
        "faixa_cartao": faixa_cartao,
        "valor_base": valor_base,
        "margem": margem,
        "banco_atual": primeiro_nome_banco(request.form.get("banco_atual")),
        "numero_contrato": limpar_texto(request.form.get("numero_contrato")),
        "parcela_atual": parse_moeda(request.form.get("parcela_atual")),
        "saldo_quitacao": parse_moeda(request.form.get("saldo_quitacao")),
        "saldo_automatico": limpar_texto(request.form.get("saldo_automatico")),
        "datas_port_refin_informadas": request.form.get("datas_port_refin_informadas", ",".join(
            campo for campo in ("data_refinanciamento", "primeiro_vencimento_port", "primeiro_vencimento_refin")
            if request.form.get(campo)
        )),
        "descontos_banco": parse_moeda(request.form.get("descontos_banco")) if limpar_texto(request.form.get("descontos_banco")) else None,
        **{campo: limpar_texto(request.form.get(campo)) for campo in (
            "data_simulacao", "data_refinanciamento", "primeiro_vencimento_port", "primeiro_vencimento_refin",
        )},
        "prazo_contrato": max(0, int(decimal_simulador(parse_moeda(request.form.get("prazo_contrato"))))),
        "parcelas_pagas": max(0, int(decimal_simulador(parse_moeda(request.form.get("parcelas_pagas"))))),
        "dia_pagamento_beneficio": max(0, min(31, int(decimal_simulador(parse_moeda(request.form.get("dia_pagamento_beneficio")))))),
        "taxa_contrato_atual": parse_percentual(request.form.get("taxa_contrato_atual")),
        "banco_destino": "QUALI" if modo_simulacao == "port_refin" else limpar_texto(request.form.get("banco_destino")),
        "tabela_port_refin": limpar_texto(request.form.get("tabela_port_refin")),
        "novo_prazo": max(0, int(decimal_simulador(parse_moeda(request.form.get("novo_prazo"))))),
        "nova_parcela": parse_moeda(request.form.get("nova_parcela")),
        "taxa_nova": parse_percentual(request.form.get("taxa_nova")),
        "coeficiente_port_refin": parse_percentual(request.form.get("coeficiente_port_refin")),
        "margem_disponivel_importada": parse_moeda(request.form.get("margem_disponivel_importada")),
        "deduzir_negativo": deduzir_negativo,
        "mensagem_modelo": mensagem_modelo,
        "observacoes": limpar_texto(request.form.get("observacoes")),
        "data_averbacao": limpar_texto(request.form.get("data_averbacao")),
    }


def calcular_simulador_inss(dados: dict[str, Any]) -> dict[str, Any]:
    if dados.get("modo_simulacao") == "port_refin":
        return calcular_simulador_port_refin(dados)

    tipo = dados.get("tipo_operacao") or "novo_valor"
    prazo = dados.get("prazo") or INSS_PRAZO_PADRAO
    faixa_cartao = dados.get("faixa_cartao") or "ate_74"
    prazos = prazos_simulador_inss()
    coef_info = prazos.get(prazo) or prazos[INSS_PRAZO_PADRAO]
    coeficiente = float(coef_info["coeficiente"])
    valor = float(dados.get("valor_base") or 0)
    parcela = 0.0
    valor_estimado = 0.0
    produto = "Novo"
    descricao = "Empréstimo novo INSS"
    prazo_label = coef_info["label"]

    if tipo == "novo_margem":
        parcela = float(dados.get("margem") or 0)
        valor_estimado = parcela / coeficiente if coeficiente else 0.0
        descricao = "Novo INSS por margem"
    else:
        valor_estimado = valor
        parcela = valor_estimado * coeficiente
        descricao = "Novo INSS por valor"

    return {
        "produto": produto,
        "descricao": descricao,
        "prazo_label": prazo_label,
        "coeficiente": coeficiente,
        "valor_estimado": round(valor_estimado, 2),
        "parcela_estimativa": round(parcela, 2),
        "mensagem": montar_mensagem_simulador_inss(dados, produto, descricao, valor_estimado, parcela, prazo_label),
    }


def montar_mensagem_simulador_inss(dados: dict[str, Any], produto: str, descricao: str, valor: float, parcela: float, prazo_label: str) -> str:
    return (
        f"Simulação INSS - {descricao}\n\n"
        f"Valor estimado: {br_moeda(valor)}\n"
        f"Parcela estimada: {br_moeda(parcela)}\n"
        f"Prazo: {prazo_label}\n\n"
        "Valores sujeitos à análise e confirmação do banco."
    )


def datas_simulador_quali(referencia: date | None = None, dia_vencimento: int | None = None) -> dict[str, str]:
    """Sugere as datas do simulador.

    O vencimento usa o dia do contrato quando disponível. Sem essa informação,
    acompanha o dia da simulação, limitado ao dia 25 do ciclo mensal.

    O primeiro vencimento da portabilidade é o próximo vencimento do contrato
    atual (um mês depois da simulação); o refinanciamento começa no mês
    seguinte. A Quali usa essas duas datas separadas: a primeira define a taxa
    da portabilidade e a segunda o coeficiente do novo contrato.

    A liberação do refinanciamento é sugerida dois dias úteis depois do início
    do ciclo calculado.
    """
    referencia = referencia or date.today()
    dia_informado = dia_vencimento if dia_vencimento and 1 <= dia_vencimento <= 31 else 0
    dia_ciclo = dia_informado or min(referencia.day, INSS_DIA_BENEFICIO_PADRAO)

    def vencimento_em(meses: int) -> date:
        mes = referencia.year * 12 + referencia.month - 1 + meses
        ano, mes_zero = divmod(mes, 12)
        return date(ano, mes_zero + 1, min(dia_ciclo, calendar.monthrange(ano, mes_zero + 1)[1]))

    pagamento = date(referencia.year, referencia.month,
                     min(dia_ciclo, calendar.monthrange(referencia.year, referencia.month)[1]))
    liberacao = pagamento
    uteis = 2
    while uteis:
        liberacao += timedelta(days=1)
        if liberacao.weekday() < 5:
            uteis -= 1
    # Nunca sugere uma liberação no passado: se o ciclo já passou, usa a
    # data da simulação.
    liberacao = max(liberacao, referencia)

    return {
        "data_simulacao": referencia.isoformat(),
        "data_refinanciamento": liberacao.isoformat(),
        "primeiro_vencimento_port": vencimento_em(1).isoformat(),
        "primeiro_vencimento_refin": vencimento_em(2).isoformat(),
    }


def dias_fluxo_cabe_no_calendario(primeiro: date, prazo: int) -> bool:
    meses_restantes = (date.max.year - primeiro.year) * 12 + 13 - primeiro.month
    return prazo <= meses_restantes


def dias_fluxo_quali(primeiro: date, referencia: date, prazo: int) -> list[int]:
    meses = primeiro.year * 12 + primeiro.month - 1
    return [
        (date((meses + indice) // 12, (meses + indice) % 12 + 1,
              min(primeiro.day, calendar.monthrange((meses + indice) // 12, (meses + indice) % 12 + 1)[1])) - referencia).days
        for indice in range(prazo)
    ]


def coeficiente_fluxo_quali(taxa: float, dias: list[int]) -> float:
    valor_presente_unitario = sum((1 + taxa) ** (-dia / 30) for dia in dias)
    return 1 / valor_presente_unitario if valor_presente_unitario > 0 else 0.0


def taxa_fluxo_quali(parcela: float, saldo: float, dias: list[int]) -> float:
    # Encontra a taxa da portabilidade pelo saldo/parcela e seus vencimentos,
    # em vez de reutilizar a taxa nominal do contrato de origem.
    inferior, superior = 0.0, 1.0
    for _ in range(80):
        taxa = (inferior + superior) / 2
        coeficiente = coeficiente_fluxo_quali(taxa, dias)
        valor_presente = parcela / coeficiente if coeficiente > 0 else 0.0
        if valor_presente > saldo:
            inferior = taxa
        else:
            superior = taxa
    return (inferior + superior) / 2


def parcelas_restantes_pelo_saldo(parcela: float, saldo: float, taxa_percentual: float, prazo_total: int) -> int | None:
    """Estima parcelas restantes a partir da parcela, saldo e taxa do contrato.

    Usa a mesma anuidade mensal do recálculo do Corban. Retorna None quando os
    dados não descrevem um saldo amortizável ou a quantidade ultrapassa o prazo.
    """
    if parcela <= 0 or saldo <= 0 or taxa_percentual < 0 or prazo_total <= 0:
        return None
    taxa = taxa_percentual / 100
    if taxa == 0:
        parcelas = saldo / parcela
    else:
        denominador = parcela - saldo * taxa
        if denominador <= 0:
            return None
        parcelas = math.log(parcela / denominador) / math.log1p(taxa)
    if not math.isfinite(parcelas):
        return None
    restantes = math.floor(parcelas + 0.5)
    return restantes if 1 <= restantes <= prazo_total else None


def decimal_simulador(valor: Any) -> Decimal:
    try:
        numero = Decimal(str(valor or 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    if not numero.is_finite() or numero.adjusted() >= getcontext().prec - 2:
        return Decimal(0)
    return numero


def centavos_simulador(valor: Decimal) -> Decimal:
    return decimal_simulador(valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def calcular_simulador_port_refin(dados: dict[str, Any]) -> dict[str, Any]:
    parcela_atual = centavos_simulador(decimal_simulador(dados.get("parcela_atual")))
    margem_importada = centavos_simulador(decimal_simulador(dados.get("margem_disponivel_importada")))
    deduzir_negativo = dados.get("deduzir_negativo") == "sim"
    valor_negativo_deduzido = abs(min(Decimal(0), margem_importada)) if deduzir_negativo else Decimal(0)
    if valor_negativo_deduzido:
        nova_parcela = max(Decimal(0), parcela_atual - valor_negativo_deduzido)
    else:
        nova_parcela = centavos_simulador(decimal_simulador(dados.get("nova_parcela"))) or parcela_atual
    saldo_quitacao = centavos_simulador(decimal_simulador(dados.get("saldo_quitacao")))
    descontos_informados = dados.get("descontos_banco") is not None
    descontos_banco = centavos_simulador(decimal_simulador(dados.get("descontos_banco")))
    novo_prazo = int(decimal_simulador(dados.get("novo_prazo")))
    taxa_nova = float(decimal_simulador(dados.get("taxa_nova")))
    coeficiente_informado = float(decimal_simulador(dados.get("coeficiente_port_refin")))
    tabela_codigo = limpar_texto(dados.get("tabela_port_refin"))
    tabela = INSS_PORT_REFIN_TABELAS_ATIVAS.get(tabela_codigo)
    taxa_contrato_atual = decimal_simulador(dados.get("taxa_contrato_atual"))
    fator_saldo = 1.0
    if tabela:
        novo_prazo = int(tabela["prazo"])
        taxa_nova = float(tabela["taxa"])
        coeficiente_informado = 0.0
        dados["novo_prazo"] = novo_prazo
        dados["taxa_nova"] = taxa_nova
        dados["coeficiente_port_refin"] = coeficiente_informado

    parcelas_abertas = max(0, int(decimal_simulador(dados.get("prazo_contrato"))) - int(decimal_simulador(dados.get("parcelas_pagas"))))
    saldo_corban = saldo_quitacao
    saldo_automatico = str(dados.get("saldo_automatico") or "").strip().lower() in {"1", "true", "sim", "on"}
    saldo_calculado_tabela = Decimal(0)
    if saldo_automatico and parcela_atual > 0 and parcelas_abertas > 0 and taxa_contrato_atual > 0:
        taxa_decimal = taxa_contrato_atual / 100
        saldo_calculado_tabela = centavos_simulador(
            parcela_atual * (1 - (1 + taxa_decimal) ** (-parcelas_abertas)) / taxa_decimal
        )
        saldo_quitacao = saldo_calculado_tabela
        dados["saldo_quitacao"] = float(saldo_quitacao)

    erros = []
    avisos = []
    if saldo_automatico and taxa_contrato_atual <= 0 and (parcela_atual > 0 or saldo_corban > 0):
        avisos.append("O saldo informado foi mantido. Informe a taxa atual do contrato para recalculá-lo.")
    if tabela_codigo and not tabela:
        erros.append(INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL)
    if parcela_atual <= 0:
        erros.append("Informe a parcela atual do contrato.")
    if saldo_quitacao <= 0:
        erros.append("Informe o saldo para quitação.")
    total_parcelas_abertas = parcela_atual * parcelas_abertas
    saldo_excede_total = bool(tabela and parcela_atual > 0 and parcelas_abertas > 0
                              and saldo_quitacao > total_parcelas_abertas)
    if saldo_excede_total:
        erros.append("O saldo para quitação não pode exceder a soma das parcelas restantes.")
    if novo_prazo <= 0:
        erros.append("Informe o novo prazo.")
    if descontos_banco < 0:
        erros.append("Os descontos do banco não podem ser negativos.")
    if tabela and saldo_quitacao > 0:
        saldo_minimo = decimal_simulador(tabela.get("saldo_minimo"))
        saldo_maximo = tabela.get("saldo_maximo")
        if saldo_minimo and saldo_quitacao < saldo_minimo:
            erros.append(f"O saldo devedor mínimo desta tabela é de {br_moeda(saldo_minimo)}.")
        if saldo_maximo is not None and saldo_quitacao > decimal_simulador(saldo_maximo):
            erros.append(f"Valor máximo do saldo devedor é de {br_moeda(float(saldo_maximo))}.")

    try:
        dia_beneficio = int(dados.get("dia_pagamento_beneficio") or 0)
    except (TypeError, ValueError, OverflowError):
        dia_beneficio = 0
    taxa_portabilidade = 0.0
    datas = {}
    try:
        referencia = date.fromisoformat(dados.get("data_simulacao") or date.today().isoformat())
    except (TypeError, ValueError):
        referencia = date.today()
    carencia_dias = int(tabela.get("carencia_dias") or 0) if tabela else 0
    try:
        defaults = datas_simulador_quali(referencia, dia_beneficio)
        primeiro_padrao = date.fromisoformat(defaults["primeiro_vencimento_refin"]) + timedelta(days=carencia_dias)
        defaults["primeiro_vencimento_refin"] = primeiro_padrao.isoformat()
    except (OverflowError, ValueError):
        defaults = {
            "data_simulacao": referencia.isoformat(), "data_refinanciamento": "",
            "primeiro_vencimento_port": "", "primeiro_vencimento_refin": "",
        }
        primeiro_padrao = None
        erros.append("A data da simulação está fora do intervalo válido.")
    referencia_newcorban = INSS_PORT_REFIN_REFERENCIA_20261130
    fator_referencia = referencia_newcorban["fatores"].get(tabela_codigo) if tabela else None
    datas_referencia = {}
    if tabela and referencia.isoformat() == referencia_newcorban["data_simulacao"]:
        datas_referencia = {
            "primeiro_vencimento_port": referencia_newcorban["primeiro_vencimento_port"],
            **referencia_newcorban["com_carencia" if carencia_dias else "sem_carencia"],
        }
        if tabela_codigo in referencia_newcorban["tabelas_com_carencia_liberadas_em_03"]:
            datas_referencia["data_refinanciamento"] = referencia_newcorban["sem_carencia"]["data_refinanciamento"]
        dia_referencia = date.fromisoformat(datas_referencia["primeiro_vencimento_port"]).day
        if dia_beneficio in (0, dia_referencia):
            defaults.update(datas_referencia)
    dias_liberacao_benchmark = tabela.get("dias_liberacao_20261105") if tabela else None
    if (referencia == date(2026, 11, 5) and dias_liberacao_benchmark is not None
            and not dados.get("data_refinanciamento")):
        defaults["data_refinanciamento"] = (
            referencia + timedelta(days=int(dias_liberacao_benchmark))
        ).isoformat()
    for campo, padrao in defaults.items():
        dados[campo] = dados.get(campo) or padrao
        try:
            datas[campo] = date.fromisoformat(dados[campo])
        except (TypeError, ValueError):
            if tabela and "Revise as datas dos vencimentos da simulação." not in erros:
                erros.append("Revise as datas dos vencimentos da simulação.")
    fluxo_valido = len(datas) == 4
    if tabela and fluxo_valido and (datas["primeiro_vencimento_port"] <= datas["data_simulacao"]
                         or datas["primeiro_vencimento_refin"] <= datas["data_refinanciamento"]
                         or datas["data_refinanciamento"] < datas["data_simulacao"]):
        erros.append("Os vencimentos devem ser posteriores à liberação, e o refinanciamento não pode anteceder a portabilidade.")
        fluxo_valido = False
    if tabela and parcelas_abertas <= 0:
        erros.append("Informe prazo original e parcelas pagas para calcular as parcelas restantes.")
    if tabela and fluxo_valido:
        fim_port = dias_fluxo_cabe_no_calendario(datas["primeiro_vencimento_port"], parcelas_abertas)
        fim_refin = dias_fluxo_cabe_no_calendario(datas["primeiro_vencimento_refin"], novo_prazo)
        if not (fim_port and fim_refin):
            erros.append("O prazo ultrapassa o intervalo válido dos vencimentos.")
            fluxo_valido = False

    origem_coeficiente = f"Tabela Quali {tabela_codigo}" if tabela else "Coeficiente informado"
    coeficiente = coeficiente_informado
    if tabela and fluxo_valido:
        coeficiente = coeficiente_fluxo_quali(taxa_nova / 100, dias_fluxo_quali(
            datas["primeiro_vencimento_refin"], datas["data_refinanciamento"], novo_prazo))
        dados["coeficiente_port_refin"] = coeficiente
    if not tabela and not tabela_codigo and coeficiente <= 0 and taxa_nova > 0 and novo_prazo > 0:
        taxa_decimal = taxa_nova / 100
        fator_anuidade = -math.expm1(-novo_prazo * math.log1p(taxa_decimal))
        coeficiente = taxa_decimal / fator_anuidade if fator_anuidade > 0 else 0.0
        origem_coeficiente = "Calculado pela taxa mensal"
    if tabela and fluxo_valido and coeficiente <= 0:
        erros.append("Não foi possível calcular o coeficiente nos vencimentos informados.")
    elif coeficiente <= 0 and not tabela and not tabela_codigo:
        erros.append("Informe o coeficiente do banco ou a nova taxa mensal.")
    elif coeficiente > 1:
        erros.append("O coeficiente precisa ser menor ou igual a 1.")

    pode_calcular = (fluxo_valido if tabela else not tabela_codigo) and 0 < coeficiente <= 1
    if saldo_excede_total:
        # No mesmo dia, a prévia dispensa capitalização do saldo. A ausência
        # de taxa válida ainda bloqueia o aproveitamento da operação.
        pode_calcular = (pode_calcular and
                         datas["data_refinanciamento"] == datas["data_simulacao"])
    valor_contrato = (
        centavos_simulador(nova_parcela / decimal_simulador(coeficiente))
        if pode_calcular else Decimal(0)
    )
    if pode_calcular and nova_parcela > 0 and valor_contrato <= 0:
        erros.append("O valor do contrato está fora do intervalo de cálculo.")
    saldo_considerado = saldo_quitacao
    if tabela and fluxo_valido and 0 < saldo_quitacao < total_parcelas_abertas:
        taxa_portabilidade = taxa_fluxo_quali(float(parcela_atual), float(saldo_quitacao), dias_fluxo_quali(
            datas["primeiro_vencimento_port"], datas["data_simulacao"], parcelas_abertas))
        if taxa_portabilidade * 100 > INSS_PORT_REFIN_TAXA_MAXIMA_PORTABILIDADE + 1e-6:
            # O NewCorban retorna os valores, mas impede a seleção da oferta.
            avisos.append(
                f"Taxa máxima da portabilidade é de {INSS_PORT_REFIN_TAXA_MAXIMA_PORTABILIDADE:.3f}%."
            )
        dias_entre_operacoes = (datas["data_refinanciamento"] - datas["data_simulacao"]).days
        saldo_considerado = centavos_simulador(
            saldo_quitacao * decimal_simulador((1 + taxa_portabilidade) ** (dias_entre_operacoes / 30))
        )
    troco_bruto = valor_contrato - saldo_considerado
    fator_liquido = INSS_PORT_REFIN_FATORES_LIQUIDOS.get(taxa_nova, 1.0) if tabela else 1.0
    vencimento_refin_padrao = primeiro_padrao
    fator_benchmark = INSS_PORT_REFIN_FATORES_NEW_CORBAN_20261105.get(tabela_codigo) if tabela else None
    if fator_referencia is not None and fluxo_valido and datas_referencia and all(
        datas[campo].isoformat() == valor for campo, valor in datas_referencia.items()
    ):
        fator_liquido = fator_referencia
    elif (tabela and fluxo_valido and fator_benchmark is not None and dias_liberacao_benchmark is not None
            and datas["data_simulacao"] == date(2026, 11, 5)
            and datas["data_refinanciamento"] == date(2026, 11, 5) + timedelta(days=int(dias_liberacao_benchmark))
            and datas["primeiro_vencimento_refin"] == vencimento_refin_padrao):
        fator_liquido = fator_benchmark
    elif tabela and fluxo_valido and datas["data_refinanciamento"] == datas["data_simulacao"]:
        fator_liquido = INSS_PORT_REFIN_FATORES_MESMO_DIA.get(taxa_nova, fator_liquido)
    elif tabela and fluxo_valido and (datas["data_refinanciamento"] - datas["data_simulacao"]).days == 2:
        fator_liquido = INSS_PORT_REFIN_FATORES_DOIS_DIAS.get(taxa_nova, fator_liquido)
    troco_automatico = (
        centavos_simulador(troco_bruto * decimal_simulador(fator_liquido)) if troco_bruto > 0 else troco_bruto
    )
    descontos_estimados = valor_contrato - saldo_quitacao - troco_automatico
    if not descontos_informados:
        descontos_banco = descontos_estimados if pode_calcular else Decimal(0)
    troco = valor_contrato - saldo_quitacao - descontos_banco if pode_calcular else Decimal(0)
    percentual_tabela = tabela.get("comissao_percentual") if tabela else 0.0
    comissao_percentual = decimal_simulador(percentual_tabela) if percentual_tabela is not None else None
    comissao_portabilidade = saldo_quitacao * comissao_percentual / 100 if comissao_percentual is not None else None
    comissao_refinanciamento = max(Decimal(0), troco) * comissao_percentual / 100 if comissao_percentual is not None else None
    comissao_total = comissao_portabilidade + comissao_refinanciamento if comissao_percentual is not None else None
    if not pode_calcular and comissao_percentual is not None:
        comissao_portabilidade = comissao_refinanciamento = comissao_total = Decimal(0)
    operacao_viavel = bool(pode_calcular and not erros and troco >= 0)

    resultado = {
        "produto": "Portabilidade com Refinanciamento",
        "descricao": "Portabilidade INSS com refinanciamento",
        "tabela_codigo": tabela_codigo if tabela else "",
        "tabela_nome": tabela["nome"] if tabela else "",
        "coeficiente": round(coeficiente, 8),
        "origem_coeficiente": origem_coeficiente,
        "valor_contrato": float(valor_contrato),
        "saldo_quitacao": float(saldo_quitacao),
        "saldo_corban": float(saldo_corban),
        "saldo_automatico": saldo_automatico and saldo_calculado_tabela > 0,
        "saldo_calculado_tabela": float(saldo_calculado_tabela),
        "saldo_considerado": float(saldo_considerado),
        "fator_saldo": fator_saldo,
        "descontos_banco": float(descontos_banco),
        "descontos_informados": descontos_informados,
        "taxa_portabilidade": None if saldo_excede_total else taxa_portabilidade * 100,
        "fator_liquido": fator_liquido,
        "troco": float(troco),
        "comissao_percentual": float(comissao_percentual) if comissao_percentual is not None else None,
        "comissao_portabilidade": float(centavos_simulador(comissao_portabilidade)) if comissao_portabilidade is not None else None,
        "comissao_refinanciamento": float(centavos_simulador(comissao_refinanciamento)) if comissao_refinanciamento is not None else None,
        "comissao_total": float(centavos_simulador(comissao_total)) if comissao_total is not None else None,
        "parcela_atual": float(parcela_atual),
        "nova_parcela": float(nova_parcela),
        "margem_disponivel_importada": float(margem_importada),
        "valor_negativo_deduzido": float(valor_negativo_deduzido),
        "deduziu_negativo": bool(valor_negativo_deduzido),
        "novo_prazo": novo_prazo,
        "parcelas_abertas": parcelas_abertas,
        "operacao_viavel": operacao_viavel,
        "pode_inserir_proposta": (
            operacao_viavel and comissao_percentual is not None
            and taxa_portabilidade * 100 <= INSS_PORT_REFIN_TAXA_MAXIMA_PORTABILIDADE + 1e-6
        ),
        "erros": erros,
        "avisos": avisos,
    }
    resultado["mensagem"] = montar_mensagem_simulador_port_refin(dados, resultado)
    return resultado


def montar_mensagem_simulador_port_refin(dados: dict[str, Any], resultado: dict[str, Any]) -> str:
    banco_atual = dados.get("banco_atual") or "não informado"
    saudacao = "Bom dia" if datetime.now().hour < 12 else "Boa tarde"
    parcela_atual = br_moeda(resultado["parcela_atual"]).replace("R$ ", "", 1)
    nova_parcela = br_moeda(resultado["nova_parcela"]).replace("R$ ", "", 1)
    troco = br_moeda(resultado["troco"]).replace("R$ ", "", 1)
    modelo = str(dados.get("mensagem_modelo") or INSS_PORT_REFIN_MENSAGEM_MODELO)
    variaveis = {
        "saudacao": saudacao,
        "banco_atual": banco_atual,
        "parcela_atual": parcela_atual,
        "nova_parcela": nova_parcela,
        "troco": troco,
    }
    for nome, valor in variaveis.items():
        modelo = modelo.replace("{" + nome + "}", str(valor))
    return modelo


def competencia_mes(valor: Any) -> date | None:
    texto = limpar_texto(valor)
    completa = re.search(r"\b(0[1-9]|[12]\d|3[01])[/.-](0[1-9]|1[0-2])[/.-](\d{4}|\d{2})\b", texto)
    if completa:
        ano = int(completa.group(3))
        if ano < 100:
            ano += 2000
        return date(ano, int(completa.group(2)), 1)
    correspondencia = re.search(r"\b(0[1-9]|1[0-2])/(\d{4})\b", texto)
    if not correspondencia:
        return None
    return date(int(correspondencia.group(2)), int(correspondencia.group(1)), 1)


def dia_do_mes(valor: Any) -> int | None:
    texto = limpar_texto(valor)
    completa = re.search(r"\b(0[1-9]|[12]\d|3[01])[/.-](0[1-9]|1[0-2])[/.-](\d{4}|\d{2})\b", texto)
    if completa:
        dia = int(completa.group(1))
        return dia if 1 <= dia <= 31 else None
    return None


def parcelas_pagas_ate_competencia(
    inicio: Any, total: int, referencia: date, dia_pagamento: int | None = None
) -> int:
    """Conta descontos já vencidos até a referência, sem antecipar o mês corrente.

    ``inicio`` é a competência inicial do desconto: o mês em que a primeira
    parcela é descontada. ``dia_pagamento`` é o dia em que o desconto acontece
    e serve apenas para não contar o mês corrente antes do vencimento. A
    competência inicial já representa a primeira parcela paga; somar um mês
    fixo adiantava uma parcela em todo extrato.
    """
    competencia_inicio = competencia_mes(inicio)
    if not competencia_inicio or total <= 0:
        return 0
    dia_pagamento = dia_pagamento or dia_do_mes(inicio)
    meses = (referencia.year - competencia_inicio.year) * 12 + referencia.month - competencia_inicio.month
    if dia_pagamento and 1 <= dia_pagamento <= 31:
        dia_vencimento = min(dia_pagamento, calendar.monthrange(referencia.year, referencia.month)[1])
        if referencia.day > dia_vencimento:
            meses += 1
    return min(total, max(0, meses))


def saldo_estimado_por_taxa(parcela: float, parcelas_restantes: int, taxa_percentual: float) -> float:
    if parcela <= 0 or parcelas_restantes <= 0:
        return 0.0
    taxa_decimal = max(0.0, taxa_percentual) / 100
    if not taxa_decimal:
        return parcela * parcelas_restantes
    return parcela * (1 - (1 + taxa_decimal) ** (-parcelas_restantes)) / taxa_decimal


def celula_extrato(valor: Any) -> str:
    return re.sub(r"\s+", " ", str(valor or "")).strip()


def data_averbacao_extrato(valor: Any) -> str:
    """Extrai a data de inclusão/averbação de uma célula ou linha do extrato."""
    valores = valor if isinstance(valor, (list, tuple)) else [valor]
    for item in valores:
        texto = celula_extrato(item)
        correspondencia = re.search(r"\b\d{2}[./-]\d{2}[./-](?:\d{2}|\d{4})\b", texto)
        if correspondencia:
            return correspondencia.group(0).replace(".", "/").replace("-", "/")
    return ""


def primeiro_desconto_extrato(valor: Any) -> str:
    """Extrai a data do primeiro desconto da linha de contrato do extrato.

    A coluna fica depois de "Valor pago" e antes das colunas de suspensão.
    Versões antigas do PDF podem deslocar colunas; por isso há um fallback que
    usa a segunda data completa da linha (a primeira é a inclusão/averbação).
    """
    valores = list(valor) if isinstance(valor, (list, tuple)) else [valor]
    if len(valores) > 17:
        texto = celula_extrato(valores[17])
        correspondencia = re.search(r"\b\d{2}[./-]\d{2}[./-](?:\d{2}|\d{4})\b", texto)
        if correspondencia:
            return correspondencia.group(0).replace(".", "/").replace("-", "/")
    datas = []
    for item in valores:
        texto = celula_extrato(item)
        for correspondencia in re.finditer(r"\b\d{2}[./-]\d{2}[./-](?:\d{2}|\d{4})\b", texto):
            datas.append(correspondencia.group(0).replace(".", "/").replace("-", "/"))
    return datas[1] if len(datas) > 1 else ""


def banco_extrato(valor: Any) -> tuple[str, str]:
    descricao = celula_extrato(valor)
    codigo = re.match(r"^(\d{3})\b", descricao)
    nomes_por_codigo = {
        "012": "INBURSA",
        "079": "PICPAY",
        "121": "AGIBANK",
        "237": "BRADESCO",
        "254": "PARANÁ",
        "329": "QI",
        "389": "MERCANTIL",
        "422": "SAFRA",
        "626": "C6",
        "643": "PINE",
        "935": "FACTA",
        "954": "DIGIO",
    }
    if codigo and codigo.group(1) in nomes_por_codigo:
        return nomes_por_codigo[codigo.group(1)], descricao
    sem_codigo = re.sub(r"^\d{3}\s*-\s*", "", descricao)
    return primeiro_nome_banco(sem_codigo), descricao


def carregar_especies_beneficios_inss() -> dict[str, str]:
    try:
        conteudo = json.loads(INSS_ESPECIES_PATH.read_text(encoding="utf-8"))
        especies = conteudo.get("especies", {})
        return {
            str(codigo).zfill(2): limpar_texto(descricao)
            for codigo, descricao in especies.items()
            if limpar_texto(descricao)
        }
    except (OSError, ValueError, TypeError):
        return {}


INSS_ESPECIES_BENEFICIOS = carregar_especies_beneficios_inss()


def codigo_especie_beneficio_inss(descricao: Any) -> str:
    texto = re.sub(r"[^A-Z0-9]+", " ", remover_acentos(limpar_texto(descricao)).upper()).strip()
    if not texto:
        return ""
    codigo_informado = re.match(r"^(\d{1,2})\b", texto)
    if codigo_informado:
        codigo = codigo_informado.group(1).zfill(2)
        if codigo in INSS_ESPECIES_BENEFICIOS:
            return codigo
    for codigo, nome in INSS_ESPECIES_BENEFICIOS.items():
        nome_normalizado = re.sub(r"[^A-Z0-9]+", " ", remover_acentos(nome).upper()).strip()
        if texto == nome_normalizado:
            return codigo
    return ""


def dados_beneficiario_extrato(texto: str) -> dict[str, str]:
    dados = {
        "nome": "",
        "nb_matricula": "",
        "especie": "",
        "especie_descricao": "",
        "dados_bancarios": "",
        "dia_pagamento_beneficio": "",
    }
    cabecalho = re.search(
        r"HIST[ÓO]RICO\s+DE\s+EMPR[ÉE]STIMO\s+CONSIGNADO\s+(.+?)\s+Benef[íÍI]cio\s+(.+?)\s+N[.º°]?\s*Benef[íÍI]cio\s*:\s*([\d.\-]+)",
        texto,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if cabecalho:
        dados["nome"] = celula_extrato(cabecalho.group(1))
        dados["especie_descricao"] = celula_extrato(cabecalho.group(2))
        dados["nb_matricula"] = normalizar_matricula(cabecalho.group(3))
        dados["especie"] = codigo_especie_beneficio_inss(dados["especie_descricao"])

    banco = re.search(r"Pago\s+em\s*:\s*(.+?)(?=\s+N[ãa]o\s+[ée]\s+pens[ãa]o\s+aliment[íÌi]cia|\r?\n)", texto, flags=re.IGNORECASE)
    meio = re.search(r"Meio\s*:\s*(.+?)(?=\s+Liberado\s+para\s+empr[ée]stimo|\r?\n)", texto, flags=re.IGNORECASE)
    agencia = re.search(r"Ag[êe]ncia\s*:\s*([^\s]+)", texto, flags=re.IGNORECASE)
    conta = re.search(r"Conta\s+Corrente\s*:\s*([^\s]+)", texto, flags=re.IGNORECASE)
    dados_conta = []
    if banco:
        valor_pago_em = celula_extrato(banco.group(1))
        data_pagamento = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", valor_pago_em)
        if data_pagamento:
            # "Pago em" é a data do pagamento do benefício. O dia se repete todo
            # mês e é o mesmo que o banco usa como vencimento das parcelas.
            dados["dia_pagamento_beneficio"] = str(int(data_pagamento.group(1)))
        else:
            dados_conta.append(f"Banco: {valor_pago_em}")
    if meio:
        dados_conta.append(f"Meio: {celula_extrato(meio.group(1))}")
    if agencia:
        dados_conta.append(f"Agência: {celula_extrato(agencia.group(1))}")
    if conta:
        dados_conta.append(f"Conta: {celula_extrato(conta.group(1))}")
    dados["dados_bancarios"] = "\n".join(dados_conta)
    return dados


def ler_extrato_emprestimo_consignado(conteudo: bytes) -> dict[str, Any]:
    if not conteudo.startswith(b"%PDF-"):
        raise ValueError("O arquivo enviado não é um PDF válido.")

    referencia: date | None = None
    linhas_contratos: list[list[Any]] = []
    textos_paginas: list[str] = []
    margem_disponivel = 0.0
    try:
        with pdfplumber.open(io.BytesIO(conteudo)) as pdf:
            if len(pdf.pages) > 100:
                raise ValueError("O extrato possui páginas demais para leitura automática.")
            for pagina in pdf.pages:
                texto = pagina.extract_text() or ""
                textos_paginas.append(texto)
                if referencia is None:
                    data_documento = re.search(r"\b(\d{2}/\d{2}/\d{4})\s+\d{2}:\d{2}:\d{2}\b", texto)
                    if data_documento:
                        referencia = datetime.strptime(data_documento.group(1), "%d/%m/%Y").date()
                for tabela in pagina.extract_tables() or []:
                    if not tabela:
                        continue
                    for linha in tabela:
                        if not linha:
                            continue
                        rotulo = remover_acentos(celula_extrato(linha[0])).upper().replace("*", "")
                        if rotulo == "MARGEM DISPONIVEL" and len(linha) > 1:
                            margem_disponivel = parse_moeda(celula_extrato(linha[1]))
                    titulo = celula_extrato(tabela[0][0] if tabela[0] else "").upper()
                    if "CONTRATOS ATIVOS E SUSPENSOS" not in titulo:
                        continue
                    linhas_contratos.extend(linha for linha in tabela[1:] if len(linha) >= 18)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Não foi possível interpretar este extrato em PDF.") from exc

    referencia = referencia or date.today()
    # O extrato é um retrato da data do documento: contar competências por
    # "hoje" somaria parcelas descontadas depois que o saldo foi fotografado.
    referencia_calculo = referencia
    dados_beneficiario = dados_beneficiario_extrato("\n".join(textos_paginas))
    try:
        dia_pagamento = int(dados_beneficiario.get("dia_pagamento_beneficio") or 0)
    except (TypeError, ValueError):
        dia_pagamento = 0
    contratos: dict[str, dict[str, Any]] = {}
    for linha in linhas_contratos:
        total_texto = re.sub(r"\D", "", celula_extrato(linha[7]))
        parcela = parse_moeda(celula_extrato(linha[8]))
        numero = re.sub(r"\s+", "", str(linha[0] or ""))
        if not numero or not total_texto or parcela <= 0:
            continue
        total = int(total_texto)
        taxa_extraida = parse_percentual(celula_extrato(linha[14]))
        taxa = taxa_extraida if taxa_extraida > 0 else 1.50
        primeiro_desconto = primeiro_desconto_extrato(linha)
        # A competência inicial marca o primeiro mês descontado. A data do
        # primeiro desconto é usada só para saber se o mês corrente já caiu;
        # usá-la como início atrasava a contagem em uma parcela.
        pagas = parcelas_pagas_ate_competencia(
            linha[5], total, referencia_calculo,
            dia_pagamento or dia_do_mes(primeiro_desconto),
        )
        restantes = max(0, total - pagas)
        banco, banco_descricao = banco_extrato(linha[1])
        saldo = round(saldo_estimado_por_taxa(parcela, restantes, taxa), 2)
        contratos[numero] = {
            "numero": numero,
            "banco": banco or banco_descricao,
            "banco_descricao": banco_descricao,
            "situacao": celula_extrato(linha[2]),
            "competencia_inicio": celula_extrato(linha[5]),
            "competencia_fim": celula_extrato(linha[6]),
            "primeiro_desconto": primeiro_desconto,
            # O Meu INSS pode deslocar a coluna de inclusão/averbação entre
            # versões do PDF; procurar a primeira data completa na linha evita
            # perder o dado quando a posição da tabela muda.
            "data_averbacao": data_averbacao_extrato(linha),
            "prazo_total": total,
            "parcelas_pagas": pagas,
            "parcelas_restantes": restantes,
            "parcela": round(parcela, 2),
            "taxa": round(taxa, 4),
            "taxa_encontrada": taxa_extraida > 0,
            "taxa_fonte": "Taxa de juros mensal do extrato" if taxa_extraida > 0 else "Taxa padrão de 1,50% a.m. (ausente no extrato)",
            "saldo_calculado": saldo,
        }

    if not contratos:
        raise ValueError("Nenhum contrato ativo ou suspenso foi encontrado no extrato.")
    return {
        "data_extrato": referencia.strftime("%d/%m/%Y"),
        "competencia_calculo": referencia_calculo.strftime("%m/%Y"),
        "contratos": list(contratos.values()),
        "margem_disponivel": round(margem_disponivel, 2),
        **dados_beneficiario,
    }


@app.post("/api/simulador-inss/ler-extrato")
def api_ler_extrato_simulador_inss():
    arquivo = request.files.get("extrato")
    if not arquivo or not arquivo.filename:
        return jsonify({"erro": "Selecione um extrato do INSS em PDF."}), 400
    if not arquivo.filename.lower().endswith(".pdf"):
        return jsonify({"erro": "Envie um arquivo no formato PDF."}), 400
    conteudo = arquivo.read(15 * 1024 * 1024 + 1)
    if len(conteudo) > 15 * 1024 * 1024:
        return jsonify({"erro": "O PDF deve ter no máximo 15 MB."}), 400
    try:
        resultado = ler_extrato_emprestimo_consignado(conteudo)
    except ValueError as exc:
        return jsonify({"erro": str(exc)}), 400
    return jsonify(resultado)




@app.route("/converter-contatos", methods=["GET", "POST"])
def converter_contatos():
    if request.method == "POST":
        arquivo = request.files.get("arquivo")
        previsualizar = request.form.get("acao") == "previsualizar"
        if not arquivo or not arquivo.filename:
            if previsualizar:
                return jsonify(erro="Selecione um arquivo CSV ou XLSX para converter."), 400
            flash("Selecione um arquivo CSV ou XLSX para converter.", "erro")
            return redirect(url_for("converter_contatos"))
        try:
            linhas, total_lidas = linhas_contatos_convertidas(arquivo)
        except Exception as exc:
            if previsualizar:
                return jsonify(erro=f"Erro ao converter arquivo: {exc}"), 400
            flash(f"Erro ao converter arquivo: {exc}", "erro")
            return redirect(url_for("converter_contatos"))

        if not linhas:
            if previsualizar:
                return jsonify(erro="Nenhum contato válido encontrado. Verifique os nomes e TELEFONE1."), 400
            flash("Nenhum contato válido encontrado. Verifique se TELEFONE1 possui números preenchidos.", "erro")
            return redirect(url_for("converter_contatos"))

        if previsualizar:
            return jsonify(contatos=linhas[:5], total=len(linhas), ignorados=total_lidas - len(linhas),
                           incomuns=sum(len(linha["numero"]) not in (12, 13) for linha in linhas))

        if request.form.get("formato") == "csv":
            saida = io.StringIO(newline="")
            writer = csv.writer(saida, delimiter=";", lineterminator="\r\n")
            writer.writerow(["nome", "numero"])
            writer.writerows((linha["nome"], linha["numero"]) for linha in linhas)
            memoria_csv = io.BytesIO(("\ufeff" + saida.getvalue()).encode("utf-8"))
            return send_file(memoria_csv, mimetype="text/csv; charset=utf-8", as_attachment=True,
                             download_name="contatos_convertidos.csv")
        memoria = gerar_excel_contatos_convertidos(linhas)
        nome_saida = f"contatos_convertidos_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        return send_file(
            memoria,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=nome_saida,
        )

    return render_template("converter_contatos.html")


@app.route("/extensao-corban/download")
def baixar_extensao_corban():
    manifest_path = EXTENSAO_CORBAN_DIR / "manifest.json"
    if not manifest_path.is_file():
        abort(404, description="A extensão do Corban não está disponível nesta instalação.")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        abort(500, description="Não foi possível preparar a extensão do Corban.")

    versao = re.sub(r"[^0-9.]", "", str(manifest.get("version") or "")) or "atual"
    extensoes_permitidas = {
        ".css", ".html", ".ico", ".jpeg", ".jpg", ".js", ".json",
        ".md", ".png", ".svg", ".webp",
    }
    arquivos = [
        caminho
        for caminho in EXTENSAO_CORBAN_DIR.rglob("*")
        if caminho.is_file()
        and not caminho.is_symlink()
        and caminho.suffix.lower() in extensoes_permitidas
        and not any(parte.startswith(".") for parte in caminho.relative_to(EXTENSAO_CORBAN_DIR).parts)
    ]
    if manifest_path not in arquivos:
        abort(500, description="O pacote da extensão do Corban está incompleto.")

    memoria = io.BytesIO()
    with zipfile.ZipFile(memoria, "w", compression=zipfile.ZIP_DEFLATED) as pacote:
        for caminho in sorted(arquivos):
            relativo = caminho.relative_to(EXTENSAO_CORBAN_DIR).as_posix()
            pacote.write(caminho, arcname=f"sistemacorban-importer/{relativo}")
    memoria.seek(0)

    resposta = send_file(
        memoria,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"sistemacorban-importer-v{versao}.zip",
    )
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.post("/api/simulador-inss/previa-port-refin")
def api_previa_port_refin():
    dados = dados_simulador_inss()
    resultado = calcular_simulador_port_refin(dados)
    if INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL in resultado["erros"]:
        return jsonify(erro=INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL), 422
    datas = {campo: dados[campo] for campo in (
        "data_simulacao", "data_refinanciamento", "primeiro_vencimento_port", "primeiro_vencimento_refin",
    )}
    resultado.pop("mensagem", None)
    resposta = jsonify(
        resultado=resultado, datas=datas,
        taxa_nova=float(decimal_simulador(dados["taxa_nova"])),
        coeficiente_port_refin=float(decimal_simulador(dados["coeficiente_port_refin"])),
    )
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/simulador-inss", methods=["GET", "POST"])
def simulador_inss():
    dados = {
        "nome": "", "cpf": "", "nascimento": "", "telefone": "", "nb_matricula": "", "especie": "",
        "endereco": "", "dados_bancarios": "", "banco_digitado": "", "promotora": "",
        "modo_simulacao": "novo", "fonte_simulacao": "extrato", "tipo_operacao": "novo_valor", "prazo": INSS_PRAZO_PADRAO,
        "faixa_cartao": "ate_74", "valor_base": 0, "margem": 0, "banco_atual": "",
        "numero_contrato": "", "parcela_atual": 0, "saldo_quitacao": 0, "prazo_contrato": 0,
        "parcelas_pagas": 0, "dia_pagamento_beneficio": "", "taxa_contrato_atual": 0, "banco_destino": "QUALI", "tabela_port_refin": "", "novo_prazo": 84, "nova_parcela": 0,
        "taxa_nova": 0, "coeficiente_port_refin": 0, "descontos_banco": None, "observacoes": "", "data_averbacao": "",
        "margem_disponivel_importada": 0, "deduzir_negativo": "nao",
        "mensagem_modelo": INSS_PORT_REFIN_MENSAGEM_MODELO,
        **datas_simulador_quali(),
    }
    resultado = None
    if request.method == "POST":
        dados = dados_simulador_inss()
        resultado = calcular_simulador_inss(dados)
        if INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL in resultado.get("erros", []):
            flash(INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL, "erro")
            return redirect(url_for("simulador_inss"))
    prazos = prazos_simulador_inss()
    return render_template(
        "simulador_inss.html",
        dados=dados,
        resultado=resultado,
        prazos=prazos,
        tabelas_port_refin=INSS_PORT_REFIN_TABELAS_ATIVAS,
        mensagem_modelo_padrao=INSS_PORT_REFIN_MENSAGEM_MODELO,
    )


@app.route("/simulador-inss/criar-proposta", methods=["POST"])
def simulador_inss_criar_proposta():
    dados_sim = dados_simulador_inss()
    if dados_sim.get("modo_simulacao") == "port_refin":
        try:
            ofertas_enviadas = json.loads(request.form.get("ofertas_port_refin") or "[]")
        except json.JSONDecodeError:
            ofertas_enviadas = []
        ofertas_enviadas = ofertas_enviadas if isinstance(ofertas_enviadas, list) else []
        if len(ofertas_enviadas) > 1:
            if len(ofertas_enviadas) > 30:
                flash("O resumo aceita no máximo 30 ofertas por vez.", "erro")
                return redirect(url_for("simulador_inss"))
            propostas_lote: list[tuple[dict[str, Any], dict[str, Any]]] = []
            contratos_no_lote: set[str] = set()
            for indice, oferta in enumerate(ofertas_enviadas, start=1):
                if not isinstance(oferta, dict) or not isinstance(oferta.get("contrato"), str):
                    flash(f"A oferta {indice} não é válida.", "erro")
                    return redirect(url_for("simulador_inss"))
                contrato = oferta["contrato"].split(" · ")
                dados_oferta = dict(dados_sim)
                dados_oferta.update({
                    "banco_atual": primeiro_nome_banco(contrato[0]),
                    "numero_contrato": limpar_texto(contrato[-1]).replace("Sem número", ""),
                    "parcela_atual": parse_moeda(oferta.get("parcelaAtual")),
                    "saldo_quitacao": parse_moeda(oferta.get("saldoEntrada", oferta.get("saldo"))),
                    "saldo_automatico": "on" if oferta.get("saldoAutomatico") is True else "",
                    "dia_pagamento_beneficio": max(0, min(31, int(decimal_simulador(
                        parse_moeda(oferta.get("diaBeneficio"))
                    )))),
                    "prazo_contrato": max(0, int(decimal_simulador(parse_moeda(oferta.get("prazoContrato"))))),
                    "parcelas_pagas": max(0, int(decimal_simulador(parse_moeda(oferta.get("parcelasPagas"))))),
                    "taxa_contrato_atual": parse_percentual(oferta.get("taxaContratoAtual")),
                    "data_averbacao": limpar_texto(oferta.get("dataAverbacao")),
                    "tabela_port_refin": limpar_texto(oferta.get("tabelaPortRefin")),
                    "novo_prazo": max(0, int(decimal_simulador(parse_moeda(oferta.get("novoPrazo"))))),
                    "nova_parcela": parse_moeda(oferta.get("novaParcela")),
                    "taxa_nova": parse_percentual(oferta.get("taxaNova")),
                    "coeficiente_port_refin": parse_percentual(oferta.get("coeficientePortRefin")),
                    "descontos_banco": parse_moeda(oferta.get("descontosBanco")) if oferta.get("descontosBanco") is not None else None,
                    "data_simulacao": limpar_texto(oferta.get("dataSimulacao")),
                    "data_refinanciamento": limpar_texto(oferta.get("dataRefinanciamento")),
                    "primeiro_vencimento_port": limpar_texto(oferta.get("primeiroVencimentoPort")),
                    "primeiro_vencimento_refin": limpar_texto(oferta.get("primeiroVencimentoRefin")),
                    "margem_disponivel_importada": parse_moeda(oferta.get("margemImportada")),
                    "deduzir_negativo": "sim" if oferta.get("deduzirNegativo") else "nao",
                })
                chave_contrato = f"{dados_oferta['banco_atual']}|{dados_oferta['numero_contrato']}".upper()
                if chave_contrato in contratos_no_lote:
                    flash(f"O contrato da oferta {indice} está repetido no Resumo de Ofertas.", "erro")
                    return redirect(url_for("simulador_inss"))
                contratos_no_lote.add(chave_contrato)
                resultado_oferta = calcular_simulador_port_refin(dados_oferta)
                if INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL in resultado_oferta["erros"]:
                    flash(f"Oferta {indice}: {INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL}", "erro")
                    return redirect(url_for("simulador_inss"))
                if resultado_oferta["comissao_percentual"] is None:
                    flash(f"Confirme a comissão da tabela da oferta {indice} antes de inserir a proposta.", "erro")
                    return redirect(url_for("simulador_inss"))
                if not resultado_oferta["pode_inserir_proposta"]:
                    motivo = " ".join(resultado_oferta["erros"] or resultado_oferta["avisos"])
                    flash(f"Revise a oferta {indice} antes de inserir as propostas. {motivo}".strip(), "erro")
                    return redirect(url_for("simulador_inss"))
                propostas_lote.append((dados_oferta, resultado_oferta))

            agora = agora_iso()
            db = get_db()
            ids_criados = []
            for dados_oferta, resultado_oferta in propostas_lote:
                proposta = proposta_vazia()
                tabela = resultado_oferta.get("tabela_nome") or "Cálculo livre"
                observacoes_oferta = [
                    "Dados preparados pelo Simulador INSS - Portabilidade com Refinanciamento.",
                    f"Contrato portado: {dados_oferta['numero_contrato'] or 'não informado'}.",
                    *([f"Data de inclusão/averbação: {dados_oferta['data_averbacao']}."] if dados_oferta["data_averbacao"] else []),
                    f"Saldo devedor informado: {br_moeda(resultado_oferta['saldo_quitacao'])}.",
                    f"Prazo total: {dados_oferta['prazo_contrato'] or 'não informado'} parcelas; parcelas pagas: {dados_oferta['parcelas_pagas'] or 'não informado'}; parcelas restantes: {max(0, dados_oferta['prazo_contrato'] - dados_oferta['parcelas_pagas']) if dados_oferta['prazo_contrato'] else 'não informado'}.",
                    f"Tabela: {resultado_oferta.get('tabela_codigo') or 'livre'} - {tabela}.",
                    f"Novo contrato estimado: {br_moeda(resultado_oferta['valor_contrato'])}; troco estimado: {br_moeda(resultado_oferta['troco'])}.",
                    f"Atualização do saldo e descontos líquidos (informados ou estimados): {br_moeda(resultado_oferta['descontos_banco'])}.",
                    f"Datas utilizadas: portabilidade {dados_oferta['data_simulacao']}, refinanciamento {dados_oferta['data_refinanciamento']}; primeiros vencimentos {dados_oferta['primeiro_vencimento_port']} / {dados_oferta['primeiro_vencimento_refin']}.",
                ]
                proposta.update({
                    "nome": dados_oferta["nome"], "cpf": dados_oferta["cpf"], "nascimento": dados_oferta["nascimento"], "nb_matricula": dados_oferta["nb_matricula"], "especie": dados_oferta["especie"],
                    "tipo_cliente": "INSS", "banco_atual": dados_oferta["banco_atual"], "banco_digitado": "QUALI", "produto": "Portabilidade com Refinanciamento", "promotora": dados_oferta["promotora"],
                    "beneficio_bloqueado": beneficio_bloqueado_global(dados_oferta["nb_matricula"]), "parcela_atual": dados_oferta["parcela_atual"], "nova_parcela": resultado_oferta["nova_parcela"],
                    "troco": resultado_oferta["saldo_quitacao"], "comissao_percentual": resultado_oferta["comissao_percentual"], "comissao": resultado_oferta["comissao_portabilidade"],
                    "refin_troco": resultado_oferta["troco"], "refin_comissao_percentual": resultado_oferta["comissao_percentual"], "refin_comissao": resultado_oferta["comissao_refinanciamento"],
                    "telefone": dados_oferta["telefone"], "endereco": dados_oferta["endereco"], "dados_bancarios": dados_oferta["dados_bancarios"],
                    "observacoes": "\n".join(observacoes_oferta),
                })
                # O Resumo de Ofertas não pede CPF nem telefone. Quando a matrícula
                # já existe, os dados cadastrais são reutilizados; caso contrário,
                # a proposta continua sendo criada para complemento posterior.
                proposta = reaproveitar_cadastro_cliente_por_matricula(proposta)
                cursor = db.execute("""INSERT INTO propostas (cliente_id, nome, cpf, nascimento, nb_matricula, especie, numero_proposta, numero_port_vinculada, numero_refin_vinculada, tipo_cliente, banco_atual, banco_destino, banco_digitado, produto, promotora, beneficio_bloqueado, valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela, troco, comissao_percentual, comissao, margem_apos, status, responsavel, telefone, endereco, dados_bancarios, data_criacao, data_atualizacao, data_encerramento, proxima_acao, data_retorno, observacoes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (salvar_cliente_dos_dados(proposta), proposta["nome"], proposta["cpf"], proposta["nascimento"], proposta["nb_matricula"], proposta["especie"], proposta["numero_proposta"], proposta["numero_port_vinculada"], proposta["numero_refin_vinculada"], proposta["tipo_cliente"], proposta["banco_atual"], proposta["banco_destino"], proposta["banco_digitado"], proposta["produto"], proposta["promotora"], proposta["beneficio_bloqueado"], proposta["valor_caiu_promotora"], proposta["valor_sacado"], hoje_iso(), proposta["parcela_atual"], proposta["nova_parcela"], proposta["troco"], proposta["comissao_percentual"], proposta["comissao"], proposta["margem_apos"], proposta["status"], proposta["responsavel"], proposta["telefone"], proposta["endereco"], proposta["dados_bancarios"], agora, agora, data_encerramento_para_status(None, proposta["status"]), proposta["proxima_acao"], proposta["data_retorno"], proposta["observacoes"]))
                proposta_id = cursor.lastrowid
                sincronizar_beneficio_bloqueado(proposta["nb_matricula"], proposta["beneficio_bloqueado"], proposta_id, agora)
                refin_id, refin_criado, refin_status = sincronizar_refin_da_portabilidade(proposta_id, proposta, agora)
                registrar_historico(proposta_id, None, proposta["status"], "Proposta criada a partir do Resumo de Ofertas do Simulador INSS.")
                if refin_id and refin_criado:
                    registrar_historico(refin_id, None, refin_status, "Refinanciamento criado automaticamente com a Portabilidade com Refinanciamento.")
                registrar_anotacao(proposta_id, proposta["observacoes"], agora)
                ids_criados.append(proposta_id)
            db.commit()
            flash(f"{len(ids_criados)} propostas inseridas a partir do Resumo de Ofertas.", "ok")
            return redirect(url_for("funil"))
        resultado = calcular_simulador_port_refin(dados_sim)
        if INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL in resultado["erros"]:
            flash(INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL, "erro")
            return redirect(url_for("simulador_inss"))
        if resultado["comissao_percentual"] is None:
            flash("Confirme a comissão desta tabela no NewCorban antes de inserir a proposta.", "erro")
            return render_template(
                "simulador_inss.html",
                dados=dados_sim,
                resultado=resultado,
                prazos=prazos_simulador_inss(),
                tabelas_port_refin=INSS_PORT_REFIN_TABELAS_ATIVAS,
                mensagem_modelo_padrao=INSS_PORT_REFIN_MENSAGEM_MODELO,
            )
        if not resultado["pode_inserir_proposta"]:
            motivo = " ".join(resultado["erros"] or resultado["avisos"])
            flash(f"Revise os dados da simulação antes de inserir a proposta. {motivo}".strip(), "erro")
            return render_template(
                "simulador_inss.html",
                dados=dados_sim,
                resultado=resultado,
                prazos=prazos_simulador_inss(),
                tabelas_port_refin=INSS_PORT_REFIN_TABELAS_ATIVAS,
                mensagem_modelo_padrao=INSS_PORT_REFIN_MENSAGEM_MODELO,
            )

        tabela = resultado.get("tabela_nome") or "Cálculo livre"
        observacoes = [
            "Dados preparados pelo Simulador INSS - Portabilidade com Refinanciamento.",
            f"Contrato portado: {dados_sim['numero_contrato'] or 'não informado'}.",
            *([f"Data de inclusão/averbação: {dados_sim['data_averbacao']}."] if dados_sim["data_averbacao"] else []),
            f"Saldo devedor informado: {br_moeda(resultado['saldo_quitacao'])}.",
            f"Prazo total: {dados_sim['prazo_contrato'] or 'não informado'} parcelas; parcelas pagas: {dados_sim['parcelas_pagas'] or 'não informado'}; parcelas restantes: {resultado['parcelas_abertas'] if dados_sim['prazo_contrato'] else 'não informado'}.",
            f"Taxa atual usada para conferência do saldo: {br_percentual(dados_sim['taxa_contrato_atual']) if dados_sim['taxa_contrato_atual'] else 'não informada'}.",
            f"Tabela: {resultado.get('tabela_codigo') or 'livre'} - {tabela}.",
            f"Novo contrato estimado: {br_moeda(resultado['valor_contrato'])}; troco estimado: {br_moeda(resultado['troco'])}.",
            f"Atualização do saldo e descontos líquidos (informados ou estimados): {br_moeda(resultado['descontos_banco'])}.",
            f"Coeficiente usado: {resultado['coeficiente']:.8f} ({resultado['origem_coeficiente']}).",
        ]
        if resultado["comissao_percentual"]:
            observacoes.append(
                f"Comissão da tabela: {br_percentual(resultado['comissao_percentual'])} na portabilidade e no refinanciamento; "
                f"total estimado: {br_moeda(resultado['comissao_total'])}."
            )
        if dados_sim["observacoes"]:
            observacoes.append(dados_sim["observacoes"])

        proposta = proposta_vazia()
        proposta.update(
            {
                "nome": dados_sim["nome"],
                "cpf": dados_sim["cpf"],
                "nascimento": dados_sim["nascimento"],
                "nb_matricula": dados_sim["nb_matricula"],
                "especie": dados_sim["especie"],
                "tipo_cliente": "INSS",
                "banco_atual": dados_sim["banco_atual"],
                "banco_digitado": dados_sim["banco_destino"] or "QUALI",
                "produto": "Portabilidade com Refinanciamento",
                "promotora": dados_sim["promotora"],
                "beneficio_bloqueado": beneficio_bloqueado_global(dados_sim["nb_matricula"]),
                "parcela_atual": dados_sim["parcela_atual"],
                "nova_parcela": resultado["nova_parcela"],
                "troco": resultado["saldo_quitacao"],
                "comissao_percentual": resultado["comissao_percentual"],
                "comissao": resultado["comissao_portabilidade"],
                "refin_troco": resultado["troco"],
                "refin_comissao_percentual": resultado["comissao_percentual"],
                "refin_comissao": resultado["comissao_refinanciamento"],
                "telefone": dados_sim["telefone"],
                "endereco": dados_sim["endereco"],
                "dados_bancarios": dados_sim["dados_bancarios"],
                "observacoes": "\n".join(observacoes),
            }
        )
        # O Extrato não informa CPF; a matrícula/NB é a chave única do cliente
        # neste fluxo e deve reaproveitar o cadastro antes de abrir a proposta.
        proposta = reaproveitar_cadastro_cliente_por_matricula(proposta)
        return render_template(
            "nova_proposta.html",
            proposta=proposta,
            origem_simulador=True,
            origem_extrato=dados_sim.get("fonte_simulacao") == "extrato",
        )

    resultado = calcular_simulador_inss(dados_sim)
    if not dados_sim["nome"]:
        flash("Informe o nome do cliente antes de criar a proposta.", "erro")
        return redirect(url_for("simulador_inss"))

    agora = agora_iso()
    dados_prop = {
        "nome": dados_sim["nome"],
        "cpf": dados_sim["cpf"],
        "nb_matricula": dados_sim["nb_matricula"],
        "numero_proposta": "",
        "numero_port_vinculada": "",
        "numero_refin_vinculada": "",
        "tipo_cliente": "INSS",
        "banco_atual": "",
        "banco_destino": "",
        "banco_digitado": dados_sim["banco_digitado"],
        "produto": resultado["produto"],
        "promotora": dados_sim["promotora"],
        "beneficio_bloqueado": beneficio_bloqueado_global(dados_sim["nb_matricula"]),
        "valor_caiu_promotora": "NÃO",
        "valor_sacado": "NÃO",
        "parcela_atual": 0,
        "nova_parcela": resultado["parcela_estimativa"],
        "troco": resultado["valor_estimado"],
        "comissao_percentual": 0,
        "comissao": 0,
        "margem_apos": "",
        "status": "Em atendimento" if status_valido("Em atendimento") else status_padrao(),
        "responsavel": vendedora_para_nova_proposta(),
        "telefone": dados_sim["telefone"],
        "endereco": "",
        "dados_bancarios": "",
        "proxima_acao": "",
        "data_retorno": "",
        "observacoes": dados_sim["observacoes"] or f"Proposta criada a partir do Simulador INSS: {resultado['descricao']} ({resultado['prazo_label']}).",
    }

    db = get_db()
    cursor = db.execute(
        """
        INSERT INTO propostas (
            cliente_id, nome, cpf, nb_matricula, numero_proposta, numero_port_vinculada, numero_refin_vinculada, tipo_cliente, banco_atual, banco_destino, banco_digitado, produto,
            promotora, beneficio_bloqueado, valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela, troco, comissao_percentual, comissao, margem_apos, status, responsavel,
            telefone, endereco, dados_bancarios, data_criacao, data_atualizacao, proxima_acao, data_retorno, observacoes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            salvar_cliente_dos_dados(dados_prop), dados_prop["nome"], dados_prop["cpf"], dados_prop["nb_matricula"], dados_prop["numero_proposta"],
            dados_prop["numero_port_vinculada"], dados_prop["numero_refin_vinculada"], dados_prop["tipo_cliente"], dados_prop["banco_atual"], dados_prop["banco_destino"], dados_prop["banco_digitado"], dados_prop["produto"],
            dados_prop["promotora"], dados_prop["beneficio_bloqueado"], dados_prop["valor_caiu_promotora"], dados_prop["valor_sacado"], hoje_iso(), dados_prop["parcela_atual"], dados_prop["nova_parcela"], dados_prop["troco"],
            dados_prop["comissao_percentual"], dados_prop["comissao"], dados_prop["margem_apos"], dados_prop["status"], dados_prop["responsavel"], dados_prop["telefone"], dados_prop["endereco"], dados_prop["dados_bancarios"],
            agora, agora, dados_prop["proxima_acao"], dados_prop["data_retorno"], dados_prop["observacoes"],
        ),
    )
    proposta_id = cursor.lastrowid
    sincronizar_beneficio_bloqueado(
        dados_prop["nb_matricula"],
        dados_prop["beneficio_bloqueado"],
        proposta_id,
        agora,
    )


    db.commit()
    registrar_historico(proposta_id, None, dados_prop["status"], "Proposta criada a partir do Simulador INSS.")
    registrar_anotacao(proposta_id, dados_prop["observacoes"], agora)
    flash("Proposta criada a partir da simulação INSS.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))


@app.route("/api/simulador-inss/prazos", methods=["GET", "POST"])
def api_prazos_simulador_inss():
    if request.method == "GET":
        return jsonify({"novo": prazos_simulador_inss()})

    payload = request.get_json(silent=True) or {}
    codigo = re.sub(r"[^a-zA-Z0-9_-]", "", limpar_texto(payload.get("codigo")))[:40]
    label = limpar_texto(payload.get("label"))[:80]
    try:
        coeficiente = float(str(payload.get("coeficiente") or "").replace(",", "."))
    except (TypeError, ValueError):
        coeficiente = 0

    if not label or coeficiente <= 0 or coeficiente > 1:
        return jsonify({"erro": "Informe o nome do prazo e um coeficiente válido."}), 400
    if not codigo:
        codigo = f"custom_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"

    prazos = prazos_simulador_inss()
    idade_atual = limpar_texto((prazos.get(codigo) or {}).get("idade"))
    prazos[codigo] = {
        "label": label,
        "coeficiente": coeficiente,
        "idade": idade_atual,
    }
    salvar_configuracao(
        CONFIG_INSS_NOVO_COEFICIENTES,
        json.dumps(prazos, ensure_ascii=False, sort_keys=True),
    )
    get_db().commit()
    return jsonify({"sucesso": True, "codigo": codigo, "novo": prazos})


@app.route("/")
def pagina_inicial():
    return redirect(url_for("funil"))


@app.route("/propostas")
def index():
    sql, params, filtros = filtros_sql()
    try:
        pagina = max(int(request.args.get("pagina", "1")), 1)
    except (TypeError, ValueError):
        pagina = 1
    por_pagina = 50
    db = get_db()
    total_filtrado = db.execute(f"SELECT COUNT(*) FROM propostas {sql}", params).fetchone()[0]
    total_paginas = max((total_filtrado + por_pagina - 1) // por_pagina, 1)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina
    propostas = db.execute(
        f"SELECT * FROM propostas {sql} ORDER BY data_atualizacao DESC, id DESC LIMIT ? OFFSET ?",
        (*params, por_pagina, offset),
    ).fetchall()
    argumentos_paginacao = request.args.to_dict(flat=True)
    argumentos_paginacao.pop("pagina", None)
    return render_template(
        "index.html",
        propostas=propostas,
        filtros=filtros,
        pagina=pagina,
        total_paginas=total_paginas,
        total_filtrado=total_filtrado,
        primeiro_registro=offset + 1 if total_filtrado else 0,
        ultimo_registro=min(offset + por_pagina, total_filtrado),
        pagina_anterior_url=url_for("index", **argumentos_paginacao, pagina=pagina - 1) if pagina > 1 else "",
        proxima_pagina_url=url_for("index", **argumentos_paginacao, pagina=pagina + 1) if pagina < total_paginas else "",
    )


@app.route("/nova", methods=["GET", "POST"])
def nova_proposta():
    if request.method == "POST":
        dados = reaproveitar_cadastro_cliente(dados_nova_proposta())
        pendentes = validar_nova_proposta(dados)
        if pendentes:
            flash("Preencha os campos obrigatórios: " + ", ".join(pendentes) + ".", "erro")
            return render_template("nova_proposta.html", proposta=dados, status_por_funil=status_por_funil())

        agora = agora_iso()
        db = get_db()
        cursor = db.execute(
            """
            INSERT INTO propostas (
                cliente_id, nome, cpf, nascimento, nb_matricula, especie, numero_proposta, numero_port_vinculada, numero_refin_vinculada, tipo_cliente, banco_atual, banco_destino, banco_digitado, produto,
                promotora, beneficio_bloqueado, valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela, troco, comissao_percentual, comissao, margem_apos, status, responsavel,
                telefone, endereco, dados_bancarios, data_criacao, data_atualizacao, data_encerramento, proxima_acao, data_retorno, observacoes
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?
            )
            """,
            (
                salvar_cliente_dos_dados(dados), dados["nome"], dados["cpf"], dados["nascimento"], dados["nb_matricula"], dados["especie"], dados["numero_proposta"],
                dados["numero_port_vinculada"], dados["numero_refin_vinculada"], dados["tipo_cliente"],
                dados["banco_atual"], dados["banco_destino"], dados["banco_digitado"], dados["produto"],
                dados["promotora"], dados["beneficio_bloqueado"], dados["valor_caiu_promotora"], dados["valor_sacado"], hoje_iso(), dados["parcela_atual"], dados["nova_parcela"], dados["troco"], dados["comissao_percentual"], dados["comissao"], dados["margem_apos"],
                dados["status"], dados["responsavel"], dados["telefone"], dados["endereco"], dados["dados_bancarios"], agora, agora,
                data_encerramento_para_status(None, dados["status"]),
                dados["proxima_acao"], dados["data_retorno"], dados["observacoes"],
            ),
        )
        proposta_id = cursor.lastrowid
        sincronizar_beneficio_bloqueado(
            dados["nb_matricula"],
            dados["beneficio_bloqueado"],
            proposta_id,
            agora,
        )
        refin_id, refin_criado, refin_status = sincronizar_refin_da_portabilidade(
            proposta_id,
            dados,
            agora,
        )
        db.commit()
        registrar_historico(
            proposta_id,
            None,
            dados["status"],
            f"Proposta criada em {dados['status']}",
        )
        if refin_id and refin_criado:
            registrar_historico(
                refin_id,
                None,
                refin_status,
                "Refinanciamento criado automaticamente com a Portabilidade com Refinanciamento.",
            )
        if dados.get("observacoes"):
            registrar_anotacao(proposta_id, dados["observacoes"], agora)

        proposta_criada = buscar_proposta(proposta_id)
        salvos = salvar_anexos_upload(
            proposta_id,
            proposta_criada or dados,
            request.files.getlist("arquivos"),
        )
        if salvos:
            registrar_historico(proposta_id, dados["status"], dados["status"], f"{salvos} anexo(s) enviado(s) na criação")
        flash("Proposta criada com sucesso.", "ok")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

    proposta = proposta_vazia()
    cliente_id = request.args.get("cliente_id", type=int)
    if cliente_id:
        cliente = get_db().execute(
            """
            SELECT id, nome, cpf, nascimento, nb_matricula, especie, telefone,
                   tipo_cliente, endereco, dados_bancarios
            FROM clientes
            WHERE id = ?
            """,
            (cliente_id,),
        ).fetchone()
        if not cliente:
            abort(404)
        proposta.update(
            {
                "nome": cliente["nome"] or "",
                "cpf": cliente["cpf"] or "",
                "nascimento": cliente["nascimento"] or "",
                "nb_matricula": cliente["nb_matricula"] or "",
                "especie": cliente["especie"] or "",
                "telefone": cliente["telefone"] or "",
                "tipo_cliente": cliente["tipo_cliente"] or "",
                "endereco": cliente["endereco"] or "",
                "dados_bancarios": cliente["dados_bancarios"] or "",
            }
        )
    return render_template("nova_proposta.html", proposta=proposta, status_por_funil=status_por_funil())


@app.route("/proposta/<int:proposta_id>/criar-refin-vinculado", methods=["POST"])
def criar_refin_vinculado(proposta_id: int):
    port = buscar_proposta(proposta_id)
    if not port:
        flash("Proposta de portabilidade não encontrada.", "erro")
        return redirect(url_for("index"))

    if not produto_eh_portabilidade_com_refin(port):
        flash("O refinanciamento vinculado só pode ser criado a partir de uma proposta de Portabilidade com Refinanciamento.", "erro")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

    numero_port = limpar_texto(port["numero_proposta"])
    numero_refin = incrementar_numero_proposta(numero_port)
    if not numero_refin:
        flash("Informe um número de proposta válido na portabilidade para gerar o refinanciamento +1.", "erro")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

    db = get_db()
    existente = db.execute(
        """
        SELECT * FROM propostas
        WHERE id <> ?
          AND UPPER(COALESCE(numero_proposta, '')) = UPPER(?)
        LIMIT 1
        """,
        (proposta_id, numero_refin),
    ).fetchone()

    agora = agora_iso()
    if existente:
        # Se o refin já existe, apenas garante o vínculo cruzado.
        db.execute(
            "UPDATE propostas SET numero_refin_vinculada = ?, data_atualizacao = ? WHERE id = ?",
            (numero_refin, agora, proposta_id),
        )
        db.execute(
            "UPDATE propostas SET numero_port_vinculada = ?, data_atualizacao = ? WHERE id = ? AND COALESCE(TRIM(numero_port_vinculada), '') = ''",
            (numero_port, agora, existente["id"]),
        )
        db.commit()
        registrar_historico(
            proposta_id,
            port["status"],
            port["status"],
            f"Refinanciamento vinculado existente localizado: nº {numero_refin}.",
        )
        flash("Refinanciamento existente vinculado à portabilidade.", "ok")
        return redirect(url_for("detalhe_proposta", proposta_id=existente["id"]))

    banco_refin = limpar_texto(port["banco_digitado"]) or banco_digitado_exibicao(port) or port["banco_atual"] or ""
    status_inicial = status_padrao()
    observacao = f"Refinanciamento criado a partir da portabilidade nº {numero_port}."

    cliente_id_refin = (
        port["cliente_id"]
        if "cliente_id" in port.keys() and port["cliente_id"]
        else salvar_cliente_dos_dados(port)
    )
    tipo_cliente_refin = limpar_texto(port["tipo_cliente"])
    if not tipo_cliente_refin and cliente_id_refin:
        cliente = db.execute("SELECT tipo_cliente FROM clientes WHERE id = ?", (cliente_id_refin,)).fetchone()
        if cliente:
            tipo_cliente_refin = limpar_texto(cliente["tipo_cliente"])
    if not tipo_cliente_refin and limpar_texto(port["especie"]):
        # Espécie numérica é um dado próprio do benefício previdenciário do INSS.
        tipo_cliente_refin = "INSS"
    bloqueio_refin = beneficio_bloqueado_global(
        port["nb_matricula"],
        port["beneficio_bloqueado"],
    )

    cursor = db.execute(
        """
        INSERT INTO propostas (
            cliente_id, nome, cpf, nascimento, nb_matricula, especie, numero_proposta, numero_port_vinculada, numero_refin_vinculada, tipo_cliente, banco_atual, banco_destino, banco_digitado, produto,
            promotora, beneficio_bloqueado, valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela, troco, comissao_percentual, comissao, margem_apos, status, responsavel,
            telefone, endereco, dados_bancarios, data_criacao, data_atualizacao, proxima_acao, data_retorno, observacoes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cliente_id_refin, port["nome"], port["cpf"], port["nascimento"], port["nb_matricula"], port["especie"], numero_refin, numero_port, "",
            tipo_cliente_refin, "", "", banco_refin, "Refinanciamento",
            port["promotora"], bloqueio_refin, "NÃO", "NÃO", hoje_iso(),
            0, 0, 0, 0, 0, "", status_inicial, port["responsavel"], port["telefone"],
            port["endereco"] if "endereco" in port.keys() else "",
            port["dados_bancarios"] if "dados_bancarios" in port.keys() else "",
            agora, agora, "", "", observacao,
        ),
    )
    refin_id = cursor.lastrowid
    db.execute(
        "UPDATE propostas SET numero_refin_vinculada = ?, data_atualizacao = ? WHERE id = ?",
        (numero_refin, agora, proposta_id),
    )
    sincronizar_beneficio_bloqueado(
        port["nb_matricula"],
        bloqueio_refin,
        refin_id,
        agora,
    )
    db.commit()

    registrar_historico(refin_id, None, status_inicial, f"Refinanciamento vinculado criado a partir da portabilidade nº {numero_port}.")
    registrar_anotacao(refin_id, observacao, agora)
    registrar_historico(proposta_id, port["status"], port["status"], f"Refinanciamento vinculado criado: nº {numero_refin}.")

    flash(f"Refinanciamento vinculado criado com nº {numero_refin}.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=refin_id))


@app.route("/proposta/<int:proposta_id>")
def detalhe_proposta(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    historico = get_db().execute(
        "SELECT * FROM historico WHERE proposta_id = ? ORDER BY data_hora ASC", (proposta_id,)
    ).fetchall()
    anotacoes = get_db().execute(
        "SELECT * FROM anotacoes WHERE proposta_id = ? ORDER BY data_hora DESC, id DESC", (proposta_id,)
    ).fetchall()
    anexos = get_db().execute(
        "SELECT * FROM anexos WHERE proposta_id = ? ORDER BY data_upload DESC, id DESC",
        (proposta_id,),
    ).fetchall()
    vinculadas = buscar_propostas_vinculadas(proposta)
    refin_vinculado = next((item for item in vinculadas if proposta_eh_refin_vinculado(item)), None)
    portabilidade_origem = buscar_portabilidade_origem_refin(proposta)
    if refin_vinculado and produto_eh_portabilidade_com_refin(proposta):
        # Depois da unificacao visual, o card de Port + Refin abre a portabilidade.
        # A anuencia continua usando os dois registros financeiros, mas agora fica
        # acessivel tanto pela operacao unificada quanto pelo refin interno.
        anuencia_refin = montar_anuencia_refin(refin_vinculado, proposta)
    else:
        anuencia_refin = montar_anuencia_refin(proposta, portabilidade_origem)
    mensagens = montar_mensagens(proposta)
    funil_proposta = funil_da_proposta(proposta)
    return render_template(
        "detalhe_proposta.html",
        proposta=proposta,
        historico=historico,
        anotacoes=anotacoes,
        anexos=anexos,
        vinculadas=vinculadas,
        refin_vinculado=refin_vinculado,
        anuencia_refin=anuencia_refin,
        pasta_anexos=pasta_cliente(proposta),
        mensagens=mensagens,
        modelos_mensagens=carregar_modelos(),
        STATUS_LIST=nomes_status(funil_proposta),
        funil=funil_proposta,
        funil_info=FUNIS[funil_proposta],
        status_por_funil=status_por_funil(),
        salvamento_automatico=True,
    )


@app.route("/proposta/<int:proposta_id>/anuencia/troco", methods=["POST"])
def atualizar_troco_anuencia(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    origem = limpar_texto(request.form.get("origem"))
    destino = url_for(
        "detalhe_proposta",
        proposta_id=proposta_id,
        aba="anuencia",
        origem=origem or None,
    )
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    refin = proposta if proposta_eh_refin_vinculado(proposta) else None
    if produto_eh_portabilidade_com_refin(proposta):
        refin = next(
            (
                item
                for item in buscar_propostas_vinculadas(proposta)
                if proposta_eh_refin_vinculado(item)
            ),
            None,
        )
    if not refin or not buscar_portabilidade_origem_refin(refin):
        flash("A anuência exige uma Port + Refin com refinanciamento vinculado.", "erro")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

    troco_informado = limpar_texto(request.form.get("troco"))
    novo_troco = parse_moeda(troco_informado)
    if not troco_informado or novo_troco <= 0:
        flash("Informe um valor de troco maior que zero.", "erro")
        return redirect(destino)

    troco_anterior = float(refin["troco"] or 0)
    if round(troco_anterior, 2) == round(novo_troco, 2):
        flash("O troco informado já está atualizado.", "ok")
        return redirect(destino)

    get_db().execute(
        "UPDATE propostas SET troco = ?, data_atualizacao = ? WHERE id = ?",
        (novo_troco, agora_iso(), refin["id"]),
    )
    get_db().commit()
    registrar_historico(
        refin["id"],
        refin["status"],
        refin["status"],
        f"Troco do refinanciamento atualizado pela anuência: {br_moeda(troco_anterior)} para {br_moeda(novo_troco)}.",
    )
    flash("Troco atualizado e anuência regenerada.", "ok")
    return redirect(destino)


@app.route("/api/propostas/buscar")
def api_buscar_propostas():
    termo_original = limpar_texto(request.args.get("q"))
    termo = termo_original.lower()
    termo_digitos = re.sub(r"\D", "", termo_original)
    if len(termo_original) < 2:
        return jsonify([])

    like = f"%{termo_original}%"
    like_digitos = f"%{termo_digitos}%" if termo_digitos else like
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    propostas = get_db().execute(
        f"""
        SELECT id, nome, cpf, telefone, status, produto, banco_digitado, banco_atual, banco_destino,
               numero_proposta, numero_port_vinculada, numero_refin_vinculada
        FROM propostas
        WHERE (
               nome LIKE ?
            OR cpf LIKE ?
            OR telefone LIKE ?
            OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(cpf, ''), '.', ''), '-', ''), ' ', ''), '/', '') LIKE ?
            OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(telefone, ''), ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?
            OR COALESCE(numero_proposta, '') LIKE ?
            OR COALESCE(numero_port_vinculada, '') LIKE ?
            OR COALESCE(numero_refin_vinculada, '') LIKE ?
        ) AND {filtro_vendedora}
        ORDER BY data_atualizacao DESC, id DESC
        LIMIT 10
        """,
        (like, like, like, like_digitos, like_digitos, like, like, like, *parametros_vendedora),
    ).fetchall()

    def match_info(p: sqlite3.Row) -> tuple[str, str]:
        campos = [
            ("Telefone", p["telefone"] or "", True),
            ("CPF", p["cpf"] or "", True),
            ("Nº proposta", p["numero_proposta"] or "", False),
            ("Nº port vinculada", p["numero_port_vinculada"] or "", False),
            ("Nº refin vinculado", p["numero_refin_vinculada"] or "", False),
            ("Nome", p["nome"] or "", False),
        ]
        for rotulo, valor, comparar_digitos in campos:
            valor_texto = str(valor)
            if comparar_digitos and termo_digitos:
                valor_digitos = re.sub(r"\D", "", valor_texto)
                if termo_digitos in valor_digitos:
                    return rotulo, valor_texto
            if termo and termo in valor_texto.lower():
                return rotulo, valor_texto
        return "Resultado", termo_original

    resultados = []
    for p in propostas:
        campo, valor = match_info(p)
        resultados.append({
            "id": p["id"],
            "nome": p["nome"] or "",
            "cpf": p["cpf"] or "",
            "telefone": p["telefone"] or "",
            "status": p["status"] or "",
            "produto": p["produto"] or "",
            "banco": banco_digitado_exibicao(p) or "",
            "match_campo": campo,
            "match_valor": valor,
            "url": url_for("detalhe_proposta", proposta_id=p["id"]),
        })
    return jsonify(resultados)


def carregar_clientes_nutricao(funil: str = FUNIL_PADRAO) -> list[dict[str, Any]]:
    funil = normalizar_funil(funil)
    etapas = nomes_status(funil)
    if "Aguardando interação" not in etapas:
        return []
    posteriores = etapas[etapas.index("Aguardando interação") + 1:]
    if not posteriores:
        return []
    filtro_funil, parametros_funil = filtro_sql_funil(funil)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora("p")
    db = get_db()
    registros = db.execute(f"""
        SELECT p.*, c.nome AS cadastro_nome, c.cpf AS cadastro_cpf,
               c.telefone AS cadastro_telefone,
               a.texto AS ultima_anotacao_texto, a.data_hora AS ultima_anotacao_em
        FROM propostas p LEFT JOIN clientes c ON c.id = p.cliente_id
        LEFT JOIN anotacoes a ON a.id = (
            SELECT a2.id FROM anotacoes a2 WHERE a2.proposta_id = p.id
            ORDER BY a2.data_hora DESC, a2.id DESC LIMIT 1
        )
        WHERE p.status IN ({','.join('?' for _ in posteriores)})
          AND {filtro_funil} AND {filtro_vendedora}
          AND (p.status NOT IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
               OR substr(p.data_encerramento, 1, 10) = ?)
        ORDER BY p.data_atualizacao DESC, p.id DESC
    """, [*posteriores, *parametros_funil, *parametros_vendedora, hoje_iso()]).fetchall()
    ids_exibidos = {row["id"] for row in registros}
    retornos = {r["cliente_chave"]: r["ultimo"] for r in db.execute(
        "SELECT cliente_chave, MAX(registrado_em) AS ultimo FROM nutricao_retornos"
        " WHERE funil = ? GROUP BY cliente_chave",
        (funil,),
    )}
    grupos: dict[str, dict[str, Any]] = {}
    for row in registros:
        p = dict(row)
        if proposta_eh_refin_vinculado(p) and p.get("portabilidade_id") in ids_exibidos:
            continue
        p["valor_liberado_nutricao"] = float(p["troco"] or 0)
        p["previsao_saldo_nutricao"] = p["data_retorno"] or ""
        if produto_eh_portabilidade_com_refin(p):
            refin_vinculado = next(
                (v for v in buscar_propostas_vinculadas(row) if proposta_eh_refin_vinculado(v)),
                None,
            )
            p["valor_liberado_nutricao"] = float(refin_vinculado["troco"] or 0) if refin_vinculado else 0.0
            if refin_vinculado and not p["previsao_saldo_nutricao"]:
                p["previsao_saldo_nutricao"] = refin_vinculado["data_retorno"] or ""
        cpf = re.sub(r"\D", "", p["cadastro_cpf"] or p["cpf"] or "")
        chave = f"cpf:{cpf}" if cpf else (
            f"cliente:{p['cliente_id']}" if p["cliente_id"] else f"proposta:{p['id']}"
        )
        if chave not in grupos:
            ultimo = retornos.get(chave, "")
            grupos[chave] = {
                "chave": chave, "nome": p["cadastro_nome"] or p["nome"], "cpf": cpf,
                "telefone": "", "propostas": [], "bloqueado": False,
                "ultimo_retorno": ultimo, "nutrido": ultimo[:10] == hoje_iso(),
            }
        cliente = grupos[chave]
        if not cliente["telefone"]:
            cliente["telefone"] = p["cadastro_telefone"] or p["telefone"] or ""
        cliente["bloqueado"] |= normalizar_bloqueado(p["beneficio_bloqueado"]) == "SIM"
        cliente["propostas"].append(p)
    return sorted(grupos.values(), key=lambda c: (c["nutrido"], c["ultimo_retorno"], c["nome"].casefold()))


@app.get("/nutricao")
def nutricao():
    funil_selecionado = funil_atual()
    clientes = carregar_clientes_nutricao(funil_selecionado)
    return render_template("nutricao.html", clientes=clientes,
                           nutridos=sum(c["nutrido"] for c in clientes),
                           funil=funil_selecionado,
                           funil_info=FUNIS[funil_selecionado])


@app.post("/nutricao/retorno")
def nutricao_retornar():
    funil = normalizar_funil(request.form.get("funil"))
    chave = request.form.get("cliente_chave", "")
    valor = request.form.get("nutrido")
    if valor not in {"SIM", "NÃO"}:
        return jsonify(erro="Marcação inválida."), 400
    if not any(c["chave"] == chave for c in carregar_clientes_nutricao(funil)):
        return jsonify(erro="Cliente não encontrado nesta fila."), 404
    db = get_db()
    if valor == "SIM":
        db.execute(
            "INSERT OR IGNORE INTO nutricao_retornos (funil, cliente_chave, dia, registrado_em)"
            " VALUES (?, ?, ?, ?)",
            (funil, chave, hoje_iso(), agora_iso()),
        )
    else:
        db.execute(
            "DELETE FROM nutricao_retornos WHERE funil = ? AND cliente_chave = ? AND dia = ?",
            (funil, chave, hoje_iso()),
        )
    db.commit()
    ultimo = db.execute(
        "SELECT MAX(registrado_em) FROM nutricao_retornos WHERE funil = ? AND cliente_chave = ?",
        (funil, chave),
    ).fetchone()[0]
    return jsonify(nutrido=valor == "SIM", ultimo=br_data_hora(ultimo) if ultimo else "Sem retorno registrado")


@app.route("/clientes")
def lista_clientes():
    termo = limpar_texto(request.args.get("q"))
    vinculo = limpar_texto(request.args.get("vinculo")).lower()
    if vinculo not in {"", "com", "sem"}:
        vinculo = ""
    try:
        pagina = max(int(request.args.get("pagina", "1")), 1)
    except (TypeError, ValueError):
        pagina = 1

    por_pagina = 100
    termo_digitos = re.sub(r"\D", "", termo)
    where = []
    params: list[Any] = []
    vinculo_sql = """
        SELECT 1
        FROM propostas p
        WHERE p.cliente_id = c.id
           OR (
                p.cpf = c.cpf
                AND NORMALIZAR_MATRICULA(p.nb_matricula) = NORMALIZAR_MATRICULA(c.nb_matricula)
           )
    """

    if termo:
        like = f"%{termo}%"
        like_digitos = f"%{termo_digitos}%" if termo_digitos else like
        where.append(
            """
            (
                c.nome LIKE ?
                OR c.cpf LIKE ?
                OR c.nb_matricula LIKE ?
                OR c.telefone LIKE ?
                OR c.tipo_cliente LIKE ?
                OR c.endereco LIKE ?
                OR c.dados_bancarios LIKE ?
                OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cpf, ''), '.', ''), '-', ''), ' ', ''), '/', '') LIKE ?
                OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.telefone, ''), ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?
            )
            """
        )
        params.extend(
            [
                like,
                like,
                like,
                like,
                like,
                like,
                like,
                like_digitos,
                like_digitos,
            ]
        )

    if vinculo == "com":
        where.append(f"EXISTS ({vinculo_sql})")
    elif vinculo == "sem":
        where.append(f"NOT EXISTS ({vinculo_sql})")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    db = get_db()
    total_filtrado = db.execute(
        f"SELECT COUNT(*) FROM clientes c {where_sql}",
        params,
    ).fetchone()[0]
    total_paginas = max((total_filtrado + por_pagina - 1) // por_pagina, 1)
    pagina = min(pagina, total_paginas)
    offset = (pagina - 1) * por_pagina

    clientes = db.execute(
        f"""
        SELECT
            c.*,
            (
                SELECT COUNT(*)
                FROM propostas p
                WHERE p.cliente_id = c.id
                   OR (
                        p.cpf = c.cpf
                        AND NORMALIZAR_MATRICULA(p.nb_matricula) = NORMALIZAR_MATRICULA(c.nb_matricula)
                   )
            ) AS propostas_total
        FROM clientes c
        {where_sql}
        ORDER BY c.nome COLLATE NOCASE ASC, c.cpf ASC, c.nb_matricula ASC
        LIMIT ? OFFSET ?
        """,
        (*params, por_pagina, offset),
    ).fetchall()

    resumo = db.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN EXISTS ({vinculo_sql}) THEN 1 ELSE 0 END) AS com_propostas,
            SUM(CASE WHEN NOT EXISTS ({vinculo_sql}) THEN 1 ELSE 0 END) AS sem_propostas
        FROM clientes c
        """
    ).fetchone()

    return render_template(
        "clientes.html",
        clientes=clientes,
        filtros={"q": termo, "vinculo": vinculo},
        resumo=resumo,
        total_filtrado=total_filtrado,
        pagina=pagina,
        total_paginas=total_paginas,
    )


@app.route("/cliente/<int:cliente_id>")
def detalhe_cliente(cliente_id: int):
    cliente = get_db().execute(
        """
        SELECT *
        FROM clientes
        WHERE id = ?
        """,
        (cliente_id,),
    ).fetchone()
    if not cliente:
        abort(404)

    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    propostas = get_db().execute(
        f"""
        SELECT id, nome, cpf, nb_matricula, status, produto, banco_digitado,
               banco_atual, banco_destino, data_atualizacao
        FROM propostas
        WHERE (
                cliente_id = ?
             OR (
                  cpf = ?
                  AND NORMALIZAR_MATRICULA(nb_matricula) = NORMALIZAR_MATRICULA(?)
             )
        ) AND {filtro_vendedora}
        ORDER BY data_atualizacao DESC, id DESC
        """,
        (cliente_id, cliente["cpf"], cliente["nb_matricula"], *parametros_vendedora),
    ).fetchall()
    return render_template(
        "detalhe_cliente.html",
        cliente=cliente,
        propostas=propostas,
    )


@app.route("/cliente/<int:cliente_id>/editar", methods=["GET", "POST"])
def editar_cliente(cliente_id: int):
    db = get_db()
    cliente = db.execute(
        "SELECT * FROM clientes WHERE id = ?",
        (cliente_id,),
    ).fetchone()
    if not cliente:
        abort(404)

    origem = url_interna_segura(
        request.values.get("origem"),
        url_for("lista_clientes"),
    )
    formulario = {
        "nome": cliente["nome"] or "",
        "cpf": cliente["cpf"] or "",
        "nascimento": cliente["nascimento"] or "",
        "nb_matricula": cliente["nb_matricula"] or "",
        "especie": cliente["especie"] or "",
        "telefone": cliente["telefone"] or "",
        "tipo_cliente": cliente["tipo_cliente"] or "",
        "endereco": cliente["endereco"] or "",
        "dados_bancarios": cliente["dados_bancarios"] or "",
    }
    erros: list[str] = []

    if request.method == "POST":
        formulario = {
            "nome": limpar_texto(request.form.get("nome")),
            "cpf": formatar_cpf(limpar_texto(request.form.get("cpf"))),
            "nascimento": limpar_texto(request.form.get("nascimento")),
            "nb_matricula": normalizar_matricula(request.form.get("nb_matricula")),
            "especie": limpar_texto(request.form.get("especie")),
            "telefone": limpar_texto(request.form.get("telefone")),
            "tipo_cliente": limpar_texto(request.form.get("tipo_cliente")),
            "endereco": limpar_texto(request.form.get("endereco")),
            "dados_bancarios": limpar_texto(request.form.get("dados_bancarios")),
        }
        if not formulario["nome"]:
            erros.append("Informe o nome do cliente.")
        if not formulario["cpf"]:
            erros.append("Informe o CPF do cliente.")
        elif (
            formulario["cpf"] != (cliente["cpf"] or "")
            and not cpf_valido(formulario["cpf"])
        ):
            erros.append("Informe um CPF válido.")
        if (
            formulario["tipo_cliente"]
            and formulario["tipo_cliente"] not in TIPOS_CLIENTE
        ):
            erros.append("Escolha um tipo de cliente válido.")

        duplicado = db.execute(
            """
            SELECT id
            FROM clientes
            WHERE cpf = ?
              AND NORMALIZAR_MATRICULA(nb_matricula) = NORMALIZAR_MATRICULA(?)
              AND id <> ?
            LIMIT 1
            """,
            (
                formulario["cpf"],
                formulario["nb_matricula"],
                cliente_id,
            ),
        ).fetchone()
        if duplicado:
            erros.append("Já existe outro cliente com este CPF e matrícula.")

        if not erros:
            agora = agora_iso()
            cpf_anterior = cliente["cpf"] or ""
            matricula_anterior = cliente["nb_matricula"] or ""
            db.execute(
                """
                UPDATE clientes
                SET nome = ?,
                    cpf = ?,
                    nascimento = ?,
                    nb_matricula = ?,
                    especie = ?,
                    telefone = ?,
                    tipo_cliente = ?,
                    endereco = ?,
                    dados_bancarios = ?,
                    data_atualizacao = ?
                WHERE id = ?
                """,
                (
                    formulario["nome"],
                    formulario["cpf"],
                    formulario["nascimento"],
                    formulario["nb_matricula"],
                    formulario["especie"],
                    formulario["telefone"],
                    formulario["tipo_cliente"],
                    formulario["endereco"],
                    formulario["dados_bancarios"],
                    agora,
                    cliente_id,
                ),
            )
            propostas_atualizadas = db.execute(
                """
                UPDATE propostas
                SET cliente_id = ?,
                    nome = ?,
                    cpf = ?,
                    nascimento = ?,
                    nb_matricula = ?,
                    especie = ?,
                    telefone = ?,
                    tipo_cliente = ?,
                    endereco = ?,
                    dados_bancarios = ?,
                    data_atualizacao = ?
                WHERE cliente_id = ?
                   OR (
                        cpf = ?
                        AND NORMALIZAR_MATRICULA(nb_matricula) = NORMALIZAR_MATRICULA(?)
                   )
                """,
                (
                    cliente_id,
                    formulario["nome"],
                    formulario["cpf"],
                    formulario["nascimento"],
                    formulario["nb_matricula"],
                    formulario["especie"],
                    formulario["telefone"],
                    formulario["tipo_cliente"],
                    formulario["endereco"],
                    formulario["dados_bancarios"],
                    agora,
                    cliente_id,
                    cpf_anterior,
                    matricula_anterior,
                ),
            ).rowcount
            db.commit()
            complemento = (
                f" {propostas_atualizadas} proposta(s) vinculada(s) também foram atualizadas."
                if propostas_atualizadas
                else ""
            )
            flash(f"Cliente atualizado com sucesso.{complemento}", "ok")
            return redirect(
                url_for(
                    "detalhe_cliente",
                    cliente_id=cliente_id,
                    origem=origem,
                )
            )

    return render_template(
        "editar_cliente.html",
        cliente=cliente,
        formulario=formulario,
        erros=erros,
        origem=origem,
    )


@app.route("/cliente/<int:cliente_id>/excluir", methods=["POST"])
def excluir_cliente(cliente_id: int):
    db = get_db()
    cliente = db.execute(
        "SELECT * FROM clientes WHERE id = ?",
        (cliente_id,),
    ).fetchone()
    destino = url_interna_segura(
        request.form.get("next") or request.referrer,
        url_for("lista_clientes"),
    )
    if not cliente:
        flash("Cliente não encontrado.", "erro")
        return redirect(destino)

    propostas_total = db.execute(
        """
        SELECT COUNT(*)
        FROM propostas
        WHERE cliente_id = ?
           OR (
                cpf = ?
                AND NORMALIZAR_MATRICULA(nb_matricula) = NORMALIZAR_MATRICULA(?)
           )
        """,
        (cliente_id, cliente["cpf"], cliente["nb_matricula"]),
    ).fetchone()[0]
    if propostas_total:
        flash(
            f"Este cliente possui {propostas_total} proposta(s) vinculada(s) e não pode ser excluído.",
            "erro",
        )
        return redirect(destino)

    db.execute("DELETE FROM clientes WHERE id = ?", (cliente_id,))
    db.commit()
    flash("Cliente excluído da base com sucesso.", "ok")
    return redirect(destino)


@app.route("/api/pesquisa-global")
def api_pesquisa_global():
    termo_original = limpar_texto(request.args.get("q"))
    termo = termo_original.lower()
    termo_digitos = re.sub(r"\D", "", termo_original)
    if len(termo_original) < 2:
        return jsonify([])

    like = f"%{termo_original}%"
    like_digitos = f"%{termo_digitos}%" if termo_digitos else like
    db = get_db()
    clientes = db.execute(
        """
        SELECT id, nome, cpf, nb_matricula, telefone, tipo_cliente, endereco, data_atualizacao
        FROM clientes
        WHERE nome LIKE ?
           OR cpf LIKE ?
           OR telefone LIKE ?
           OR nb_matricula LIKE ?
           OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(cpf, ''), '.', ''), '-', ''), ' ', ''), '/', '') LIKE ?
           OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(telefone, ''), ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?
        ORDER BY data_atualizacao DESC, id DESC
        LIMIT 10
        """,
        (like, like, like, like, like_digitos, like_digitos),
    ).fetchall()
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    propostas = db.execute(
        f"""
        SELECT id, nome, cpf, telefone, status, produto, banco_digitado, banco_atual, banco_destino,
               numero_proposta, numero_port_vinculada, numero_refin_vinculada
        FROM propostas
        WHERE (
               nome LIKE ?
            OR cpf LIKE ?
            OR telefone LIKE ?
            OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(cpf, ''), '.', ''), '-', ''), ' ', ''), '/', '') LIKE ?
            OR REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(telefone, ''), ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?
            OR COALESCE(numero_proposta, '') LIKE ?
            OR COALESCE(numero_port_vinculada, '') LIKE ?
            OR COALESCE(numero_refin_vinculada, '') LIKE ?
        ) AND {filtro_vendedora}
        ORDER BY data_atualizacao DESC, id DESC
        LIMIT 10
        """,
        (like, like, like, like_digitos, like_digitos, like, like, like, *parametros_vendedora),
    ).fetchall()

    def match_info_cliente(cliente: sqlite3.Row) -> tuple[str, str]:
        campos = [
            ("CPF", cliente["cpf"] or "", True),
            ("Telefone", cliente["telefone"] or "", True),
            ("Matrícula", cliente["nb_matricula"] or "", False),
            ("Nome", cliente["nome"] or "", False),
        ]
        for rotulo, valor, comparar_digitos in campos:
            valor_texto = str(valor)
            if comparar_digitos and termo_digitos:
                if termo_digitos in re.sub(r"\D", "", valor_texto):
                    return rotulo, valor_texto
            if termo and termo in valor_texto.lower():
                return rotulo, valor_texto
        return "Resultado", termo_original

    def match_info_proposta(proposta: sqlite3.Row) -> tuple[str, str]:
        campos = [
            ("Telefone", proposta["telefone"] or "", True),
            ("CPF", proposta["cpf"] or "", True),
            ("Nº proposta", proposta["numero_proposta"] or "", False),
            ("Nº port vinculada", proposta["numero_port_vinculada"] or "", False),
            ("Nº refin vinculado", proposta["numero_refin_vinculada"] or "", False),
            ("Nome", proposta["nome"] or "", False),
        ]
        for rotulo, valor, comparar_digitos in campos:
            valor_texto = str(valor)
            if comparar_digitos and termo_digitos:
                if termo_digitos in re.sub(r"\D", "", valor_texto):
                    return rotulo, valor_texto
            if termo and termo in valor_texto.lower():
                return rotulo, valor_texto
        return "Resultado", termo_original

    resultados = []
    for cliente in clientes:
        campo, valor = match_info_cliente(cliente)
        resultados.append(
            {
                "id": cliente["id"],
                "tipo_resultado": "cliente",
                "nome": cliente["nome"] or "",
                "cpf": cliente["cpf"] or "",
                "telefone": cliente["telefone"] or "",
                "matricula": cliente["nb_matricula"] or "",
                "status": "Cliente cadastrado",
                "produto": cliente["tipo_cliente"] or "",
                "banco": "",
                "match_campo": campo,
                "match_valor": valor,
                "url": url_for("detalhe_cliente", cliente_id=cliente["id"]),
            }
        )

    for proposta in propostas:
        campo, valor = match_info_proposta(proposta)
        resultados.append(
            {
                "id": proposta["id"],
                "tipo_resultado": "proposta",
                "nome": proposta["nome"] or "",
                "cpf": proposta["cpf"] or "",
                "telefone": proposta["telefone"] or "",
                "matricula": "",
                "status": proposta["status"] or "",
                "produto": proposta["produto"] or "",
                "banco": banco_digitado_exibicao(proposta) or "",
                "match_campo": campo,
                "match_valor": valor,
                "url": url_for("detalhe_proposta", proposta_id=proposta["id"]),
            }
        )
    return jsonify(resultados)



@app.route("/api/clientes/por-cpf")
def api_clientes_por_cpf():
    cpf = formatar_cpf(limpar_texto(request.args.get("cpf")))
    if len(re.sub(r"\D", "", cpf)) < 11:
        return jsonify([])
    clientes = get_db().execute(
        """
        SELECT id, nome, cpf, nascimento, nb_matricula, especie, telefone,
               tipo_cliente, endereco, dados_bancarios, data_atualizacao
        FROM clientes
        WHERE cpf = ?
        ORDER BY
            CASE WHEN COALESCE(NULLIF(nb_matricula, ''), '') = '' THEN 1 ELSE 0 END,
            nb_matricula ASC,
            data_atualizacao DESC,
            id DESC
        """,
        (cpf,),
    ).fetchall()

    # Evita sugestões duplicadas para o mesmo CPF + matrícula.
    # Também evita mostrar "Sem matrícula" quando já existe uma matrícula real para o CPF,
    # porque isso confundiria o cadastro de nova proposta.
    por_matricula = {}
    possui_matricula_real = any((c["nb_matricula"] or "").strip() for c in clientes)

    for c in clientes:
        nb = normalizar_matricula(c["nb_matricula"])
        if not nb and possui_matricula_real:
            continue
        chave = nb or "__sem_matricula__"
        if chave not in por_matricula:
            por_matricula[chave] = c

    resposta = []
    for idx, c in enumerate(por_matricula.values(), start=1):
        nb = normalizar_matricula(c["nb_matricula"])
        label = f"Matrícula {idx}: {nb}" if nb else "Sem matrícula cadastrada"
        resposta.append({
            "id": c["id"],
            "label": label,
            "nome": c["nome"] or "",
            "cpf": c["cpf"] or "",
            "nascimento": c["nascimento"] or "",
            "nb_matricula": nb,
            "especie": c["especie"] or "",
            "telefone": c["telefone"] or "",
            "tipo_cliente": c["tipo_cliente"] or "",
            "endereco": c["endereco"] or "",
            "dados_bancarios": c["dados_bancarios"] or "",
            "beneficio_bloqueado": beneficio_bloqueado_global(nb),
        })
    return jsonify(resposta)


@app.post("/api/corban/complementar")
def api_corban_complementar():
    """Complementa os campos vazios da proposta com os dados do Corban.

    Recebe os dados atuais do formulário e o payload enviado pela extensão do
    Sistemacorban. Compara com o cadastro do cliente e devolve apenas os campos
    que podem ser preenchidos, sem sobrescrever o extrato nem o cadastro.
    """
    payload = request.get_json(silent=True) or {}
    proposta = payload.get("proposta") if isinstance(payload.get("proposta"), dict) else {}
    corban = payload.get("corban") if isinstance(payload.get("corban"), dict) else {}
    if not proposta:
        return jsonify({"sucesso": False, "erro": "Os dados da proposta não foram enviados."}), 400

    try:
        dados_corban = normalizar_dados_corban(corban)
        cpf = limpar_texto(proposta.get("cpf")) or dados_corban.get("cpf", "")
        nb = limpar_texto(proposta.get("nb_matricula")) or dados_corban.get("nb_matricula", "")
        cliente = buscar_cadastro_cliente_para_corban(cpf, nb)
        resultado = complementar_proposta_com_corban(proposta, corban, cliente)
    except Exception:
        app.logger.exception("Falha ao complementar os dados da base do Corban")
        return (
            jsonify(
                {
                    "sucesso": False,
                    "erro": "Não foi possível consultar a base do Corban agora. Os dados atuais foram preservados.",
                }
            ),
            500,
        )

    return jsonify(
        {
            "sucesso": True,
            "encontrado": resultado["encontrado"],
            "campos": resultado["campos"],
            "preenchidos": resultado["preenchidos"],
            "ignorados": resultado["ignorados"],
            "mensagem": resultado["mensagem"],
        }
    )


@app.route("/proposta/<int:proposta_id>/anexos", methods=["POST"])
def enviar_anexos(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))

    arquivos = request.files.getlist("arquivos")
    if not any(arquivo and arquivo.filename for arquivo in arquivos):
        flash("Selecione pelo menos um arquivo para anexar.", "erro")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

    salvos = salvar_anexos_upload(proposta_id, proposta, arquivos)
    if salvos:
        registrar_historico(proposta_id, proposta["status"], proposta["status"], f"{salvos} anexo(s) enviado(s)")
        flash(f"{salvos} arquivo(s) anexado(s) na pasta do cliente.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))


@app.route("/anexo/<int:anexo_id>/baixar")
def baixar_anexo(anexo_id: int):
    anexo = get_db().execute("SELECT * FROM anexos WHERE id = ?", (anexo_id,)).fetchone()
    if not anexo:
        flash("Anexo não encontrado.", "erro")
        return redirect(url_for("index"))
    caminho = Path(anexo["caminho"])
    if not caminho.exists():
        flash("O arquivo não foi encontrado na pasta do cliente.", "erro")
        return redirect(request.referrer or url_for("index"))
    return send_file(caminho, as_attachment=True, download_name=anexo["nome_original"])


@app.route("/anexo/<int:anexo_id>/excluir", methods=["POST"])
def excluir_anexo(anexo_id: int):
    db = get_db()
    anexo = db.execute("SELECT * FROM anexos WHERE id = ?", (anexo_id,)).fetchone()
    if not anexo:
        flash("Anexo não encontrado.", "erro")
        return redirect(url_for("index"))
    proposta_id = anexo["proposta_id"]
    caminho = Path(anexo["caminho"])
    try:
        if caminho.exists():
            caminho.unlink()
    except OSError as exc:
        flash(f"Registro removido, mas não foi possível apagar o arquivo: {exc}", "erro")
    db.execute("DELETE FROM anexos WHERE id = ?", (anexo_id,))
    db.commit()
    flash("Anexo removido.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))


@app.route("/proposta/<int:proposta_id>/anotacao", methods=["POST"])
def adicionar_anotacao(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    texto = limpar_texto(request.form.get("texto"))
    if not texto:
        flash("Digite uma anotação antes de salvar.", "erro")
        return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))
    registrar_anotacao(proposta_id, texto)
    registrar_historico(proposta_id, proposta["status"], proposta["status"], "Nova anotação adicionada")
    flash("Anotação adicionada ao histórico da proposta.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))

@app.route("/proposta/<int:proposta_id>/verificacao", methods=["POST"])
def atualizar_verificacao(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"
    if not proposta:
        if is_fetch:
            return jsonify({"success": False, "message": "Proposta não encontrada.", "proposta_id": proposta_id}), 404
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    origem = url_interna_com_parametros(
        url_retorno_padrao(),
        "/funil",
        destaque_proposta=proposta_id,
    )
    verificado = normalizar_sim_nao(request.form.get("verificado"))
    data_verificacao = hoje_iso() if verificado == "SIM" else None
    vinculadas = buscar_vinculadas_para_verificacao(proposta) if verificado == "SIM" else []
    alvos = [proposta, *vinculadas]
    ids_alvos = list(dict.fromkeys(alvo["id"] for alvo in alvos))
    placeholders = ",".join("?" for _ in ids_alvos)
    atualizado_em = agora_iso()
    get_db().execute(
        f"""
        UPDATE propostas
        SET data_verificacao = ?, data_atualizacao = ?
        WHERE id IN ({placeholders})
        """,
        (data_verificacao, atualizado_em, *ids_alvos),
    )
    get_db().commit()
    for alvo in alvos:
        eh_origem = alvo["id"] == proposta_id
        if verificado == "SIM":
            observacao = (
                "Proposta marcada como verificada hoje"
                if eh_origem
                else f"Verificação de hoje sincronizada com a proposta vinculada {proposta_id}"
            )
        else:
            observacao = "Verificação diária removida"
        registrar_historico(
            alvo["id"],
            alvo["status"],
            alvo["status"],
            observacao,
        )
    mensagem = (
        f"Verificação diária atualizada em {len(ids_alvos)} propostas vinculadas."
        if len(ids_alvos) > 1
        else "Verificação diária atualizada."
    )
    if is_fetch:
        return jsonify({
            "success": True,
            "message": mensagem,
            "proposta_id": proposta_id,
            "proposta_ids": ids_alvos,
            "verificado": verificado == "SIM",
            "status_texto": "Verificado hoje" if verificado == "SIM" else "Não verificado hoje",
        })
    flash(mensagem, "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id, origem=origem))


@app.route("/proposta/<int:proposta_id>/contatado-hoje", methods=["POST"])
def marcar_contatado_hoje(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"
    if not proposta:
        if is_fetch:
            return jsonify({"success": False, "message": "Proposta não encontrada.", "proposta_id": proposta_id}), 404
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))

    registrar_historico(proposta_id, proposta["status"], proposta["status"], "Contato realizado hoje")
    if is_fetch:
        return jsonify({
            "success": True,
            "message": "Contato registrado.",
            "proposta_id": proposta_id,
            "ultima_interacao": "Hoje",
        })
    flash("Contato registrado.", "ok")
    return redirect(url_interna_segura(request.form.get("next") or request.referrer, "/hoje"))


@app.route("/tarefas/nova", methods=["GET", "POST"])
def nova_tarefa():
    origem = url_retorno_padrao()
    proposta = None
    proposta_id_txt = limpar_texto(request.values.get("proposta_id"))
    if proposta_id_txt.isdigit():
        proposta = buscar_proposta(int(proposta_id_txt))

    if request.method == "POST":
        dados, erros = dados_formulario_tarefa()
        proposta = buscar_proposta(dados["proposta_id"]) if dados.get("proposta_id") else None
        if erros:
            for erro in erros:
                flash(erro, "erro")
            return render_template(
                "tarefa_form.html",
                tarefa=dados,
                proposta_vinculada=proposta,
                modo="nova",
                next_url=origem,
                titulo="Nova tarefa",
                subtitulo="Crie uma tarefa manual para a agenda.",
            )

        agora = agora_iso()
        cursor = get_db().execute(
            """
            INSERT INTO tarefas (
                titulo, descricao, data_tarefa, horario, prioridade, status, categoria,
                proposta_id, criado_em, concluido_em, atualizado_em, notificar, notificado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dados["titulo"], dados["descricao"], dados["data_tarefa"], dados["horario"],
                dados["prioridade"], dados["status"], dados["categoria"], dados["proposta_id"],
                agora, agora if dados["status"] == "concluida" else None, agora,
                dados["notificar"], None,
            ),
        )
        get_db().commit()
        flash("Tarefa criada com sucesso.", "ok")
        return redirect(origem)

    tarefa = tarefa_vazia(proposta)
    data_informada = parse_data_iso(request.args.get("data"))
    if data_informada:
        tarefa["data_tarefa"] = data_informada
    horario_informado = normalizar_horario(request.args.get("horario"))
    if horario_informado:
        tarefa["horario"] = horario_informado
    return render_template(
        "tarefa_form.html",
        tarefa=tarefa,
        proposta_vinculada=proposta,
        modo="nova",
        next_url=origem,
        titulo="Nova tarefa",
        subtitulo="Crie uma tarefa manual para a agenda.",
    )


@app.route("/tarefas/<int:tarefa_id>/editar", methods=["GET", "POST"])
def editar_tarefa(tarefa_id: int):
    tarefa = buscar_tarefa(tarefa_id)
    if not tarefa:
        flash("Tarefa não encontrada.", "erro")
        return redirect(url_for("hoje"))

    origem = url_retorno_padrao()
    proposta = buscar_proposta(tarefa["proposta_id"]) if tarefa["proposta_id"] else None
    if request.method == "POST":
        dados, erros = dados_formulario_tarefa()
        proposta = buscar_proposta(dados["proposta_id"]) if dados.get("proposta_id") else None
        if erros:
            for erro in erros:
                flash(erro, "erro")
            return render_template(
                "tarefa_form.html",
                tarefa={**dict(tarefa), **dados},
                proposta_vinculada=proposta,
                modo="editar",
                next_url=origem,
                titulo="Editar tarefa",
                subtitulo="Atualize a tarefa manual.",
            )

        concluido_em = tarefa["concluido_em"]
        if dados["status"] == "concluida" and not concluido_em:
            concluido_em = agora_iso()
        if dados["status"] != "concluida":
            concluido_em = None
        get_db().execute(
            """
            UPDATE tarefas
            SET titulo = ?, descricao = ?, data_tarefa = ?, horario = ?, prioridade = ?,
                status = ?, categoria = ?, proposta_id = ?, concluido_em = ?, atualizado_em = ?,
                notificar = ?, notificado_em = ?
            WHERE id = ?
            """,
            (
                dados["titulo"], dados["descricao"], dados["data_tarefa"], dados["horario"],
                dados["prioridade"], dados["status"], dados["categoria"], dados["proposta_id"],
                concluido_em, agora_iso(), dados["notificar"], None, tarefa_id,
            ),
        )
        get_db().commit()
        flash("Tarefa atualizada.", "ok")
        return redirect(origem)

    return render_template(
        "tarefa_form.html",
        tarefa=tarefa,
        proposta_vinculada=proposta,
        modo="editar",
        next_url=origem,
        titulo="Editar tarefa",
        subtitulo="Atualize a tarefa manual.",
    )


@app.route("/tarefas/<int:tarefa_id>/concluir", methods=["POST"])
def concluir_tarefa(tarefa_id: int):
    tarefa = buscar_tarefa(tarefa_id)
    if not tarefa:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"success": False, "message": "Tarefa não encontrada.", "tarefa_id": tarefa_id}), 404
        flash("Tarefa não encontrada.", "erro")
        return redirect(url_for("hoje"))
    agora = agora_iso()
    get_db().execute(
        "UPDATE tarefas SET status = 'concluida', concluido_em = ?, atualizado_em = ? WHERE id = ?",
        (agora, agora, tarefa_id),
    )
    get_db().commit()
    return resposta_tarefa(tarefa_id, "Tarefa concluída.")


@app.route("/tarefas/<int:tarefa_id>/adiar", methods=["POST"])
def adiar_tarefa(tarefa_id: int):
    tarefa = buscar_tarefa(tarefa_id)
    if not tarefa:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"success": False, "message": "Tarefa não encontrada.", "tarefa_id": tarefa_id}), 404
        flash("Tarefa não encontrada.", "erro")
        return redirect(url_for("hoje"))
    nova_data = parse_data_iso(request.form.get("nova_data"))
    if not nova_data:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"success": False, "message": "Informe uma nova data.", "tarefa_id": tarefa_id}), 400
        flash("Informe uma nova data.", "erro")
        return redirect(request.form.get("next") or url_for("hoje"))
    get_db().execute(
        """
        UPDATE tarefas
        SET data_tarefa = ?, status = 'adiada', concluido_em = NULL, notificado_em = NULL, atualizado_em = ?
        WHERE id = ?
        """,
        (nova_data, agora_iso(), tarefa_id),
    )
    get_db().commit()
    return resposta_tarefa(tarefa_id, "Tarefa adiada.")


@app.route("/tarefas/<int:tarefa_id>/cancelar", methods=["POST"])
def cancelar_tarefa(tarefa_id: int):
    tarefa = buscar_tarefa(tarefa_id)
    if not tarefa:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"success": False, "message": "Tarefa não encontrada.", "tarefa_id": tarefa_id}), 404
        flash("Tarefa não encontrada.", "erro")
        return redirect(url_for("hoje"))
    get_db().execute(
        "UPDATE tarefas SET status = 'cancelada', concluido_em = NULL, atualizado_em = ? WHERE id = ?",
        (agora_iso(), tarefa_id),
    )
    get_db().commit()
    return resposta_tarefa(tarefa_id, "Tarefa cancelada.")


@app.route("/tarefas/<int:tarefa_id>/excluir", methods=["POST"])
def excluir_tarefa(tarefa_id: int):
    tarefa = buscar_tarefa(tarefa_id)
    if not tarefa:
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"success": False, "message": "Tarefa não encontrada.", "tarefa_id": tarefa_id}), 404
        flash("Tarefa não encontrada.", "erro")
        return redirect(url_for("hoje"))
    get_db().execute("DELETE FROM tarefas WHERE id = ?", (tarefa_id,))
    get_db().commit()
    if request.headers.get("X-Requested-With") == "fetch":
        alerta_agenda = agenda_alerta_info()
        return jsonify({
            "success": True,
            "message": "Tarefa excluída.",
            "tarefa_id": tarefa_id,
            "status": "excluida",
            "agenda_alerta_ativo": alerta_agenda["ativo"],
            "agenda_alerta_total": alerta_agenda["total"],
        })
    flash("Tarefa excluída.", "ok")
    return redirect(url_interna_segura(request.form.get("next") or request.referrer, "/hoje"))


@app.route("/mensagens")
def modelos_mensagens_page():
    return render_template(
        "modelos_mensagens.html",
        modelos_mensagens=carregar_modelos(),
        titulo="Modelos de mensagens",
        subtitulo="Cadastre, edite e exclua modelos usados nas propostas.",
    )


@app.route("/mensagens/modelos", methods=["POST"])
def atualizar_modelos_mensagens():
    """Compatibilidade com a tela antiga: atualiza todos os modelos enviados no formulário."""
    db = get_db()
    modelos_atuais = carregar_modelos()

    for ordem, nome in enumerate(modelos_atuais.keys(), start=1):
        campo = f"modelo__{nome}"
        texto = request.form.get(campo)
        texto_final = texto if texto is not None else modelos_atuais[nome]
        db.execute(
            """
            INSERT OR REPLACE INTO modelos_mensagens (nome, texto, ordem, data_atualizacao)
            VALUES (?, ?, ?, ?)
            """,
            (nome, texto_final, ordem, agora_iso()),
        )

    db.commit()
    exportar_modelos_para_json()
    flash("Mensagens padrão atualizadas.", "ok")
    destino = request.form.get("next") or request.referrer or url_for("index")
    return redirect(destino)


@app.route("/mensagens/modelos/adicionar", methods=["POST"])
def adicionar_modelo_mensagem():
    db = get_db()
    nome = limpar_texto(request.form.get("nome_modelo"))
    texto = (request.form.get("texto_modelo") or "").strip()

    if not nome or not texto:
        flash("Informe o nome e o texto do modelo.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))

    existente = db.execute("SELECT nome FROM modelos_mensagens WHERE LOWER(nome) = LOWER(?)", (nome,)).fetchone()
    if existente:
        flash("Já existe um modelo com esse nome.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))

    maior_ordem = db.execute("SELECT COALESCE(MAX(ordem), 0) AS maior FROM modelos_mensagens").fetchone()["maior"]
    db.execute(
        """
        INSERT INTO modelos_mensagens (nome, texto, ordem, data_atualizacao)
        VALUES (?, ?, ?, ?)
        """,
        (nome, texto, maior_ordem + 1, agora_iso()),
    )
    reativar_modelo_excluido(db, "proposta", nome)
    db.commit()
    exportar_modelos_para_json()
    flash("Modelo de mensagem adicionado.", "ok")
    return redirect(request.form.get("next") or request.referrer or url_for("index"))


@app.route("/mensagens/modelos/editar", methods=["POST"])
def editar_modelo_mensagem():
    db = get_db()
    nome_original = request.form.get("nome_original") or ""
    nome_novo = limpar_texto(request.form.get("nome_modelo"))
    texto = (request.form.get("texto_modelo") or "").strip()

    if not nome_original or not nome_novo or not texto:
        flash("Informe o nome e o texto do modelo para editar.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))

    atual = db.execute("SELECT nome, ordem FROM modelos_mensagens WHERE nome = ?", (nome_original,)).fetchone()
    if not atual:
        flash("Modelo não encontrado.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))

    if nome_novo != nome_original:
        duplicado = db.execute("SELECT nome FROM modelos_mensagens WHERE LOWER(nome) = LOWER(?)", (nome_novo,)).fetchone()
        if duplicado:
            flash("Já existe outro modelo com esse nome.", "erro")
            return redirect(request.form.get("next") or request.referrer or url_for("index"))

    db.execute(
        """
        UPDATE modelos_mensagens
        SET nome = ?, texto = ?, data_atualizacao = ?
        WHERE nome = ?
        """,
        (nome_novo, texto, agora_iso(), nome_original),
    )
    if nome_novo.casefold() != nome_original.casefold():
        registrar_modelo_excluido(db, "proposta", nome_original)
        reativar_modelo_excluido(db, "proposta", nome_novo)
    db.commit()
    exportar_modelos_para_json()
    flash("Modelo de mensagem atualizado.", "ok")
    return redirect(request.form.get("next") or request.referrer or url_for("index"))


@app.route("/mensagens/modelos/excluir", methods=["POST"])
def excluir_modelo_mensagem():
    db = get_db()
    nome = request.form.get("nome_modelo") or ""
    total = db.execute("SELECT COUNT(*) AS total FROM modelos_mensagens").fetchone()["total"]
    if total <= 1:
        flash("Mantenha pelo menos um modelo de mensagem cadastrado.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))

    excluido = db.execute("DELETE FROM modelos_mensagens WHERE nome = ?", (nome,))
    if not excluido.rowcount:
        flash("Modelo de mensagem não encontrado.", "erro")
        return redirect(request.form.get("next") or request.referrer or url_for("index"))
    registrar_modelo_excluido(db, "proposta", nome)
    db.commit()
    exportar_modelos_para_json()
    flash("Modelo de mensagem excluído.", "ok")
    return redirect(request.form.get("next") or request.referrer or url_for("index"))



@app.route("/gerador-mensagens")
def gerador_mensagens_page():
    return render_template(
        "gerador_mensagens.html",
        modelos_gerador=carregar_modelos_gerador(),
        titulo="Gerador de mensagens",
        subtitulo="Preencha os valores, selecione um modelo e copie a mensagem pronta.",
    )


@app.route("/gerador-mensagens/modelos/adicionar", methods=["POST"])
def adicionar_modelo_gerador():
    db = get_db()
    nome = limpar_texto(request.form.get("nome_modelo"))
    texto = (request.form.get("texto_modelo") or "").strip()
    if not nome or not texto:
        flash("Informe o nome e o texto do modelo.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    existente = db.execute(
        "SELECT nome FROM modelos_gerador_mensagens WHERE LOWER(nome) = LOWER(?)",
        (nome,),
    ).fetchone()
    if existente:
        flash("Já existe um modelo com esse nome.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    maior_ordem = db.execute("SELECT COALESCE(MAX(ordem), 0) AS maior FROM modelos_gerador_mensagens").fetchone()["maior"]
    db.execute(
        """
        INSERT INTO modelos_gerador_mensagens (nome, texto, ordem, data_atualizacao)
        VALUES (?, ?, ?, ?)
        """,
        (nome, texto, maior_ordem + 1, agora_iso()),
    )
    reativar_modelo_excluido(db, "gerador", nome)
    db.commit()
    flash("Modelo do gerador adicionado.", "ok")
    return redirect(url_for("gerador_mensagens_page"))


@app.route("/gerador-mensagens/modelos/editar", methods=["POST"])
def editar_modelo_gerador():
    db = get_db()
    nome_original = request.form.get("nome_original") or ""
    nome_novo = limpar_texto(request.form.get("nome_modelo"))
    texto = (request.form.get("texto_modelo") or "").strip()
    if not nome_original or not nome_novo or not texto:
        flash("Informe o nome e o texto do modelo para editar.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    atual = db.execute("SELECT nome, ordem FROM modelos_gerador_mensagens WHERE nome = ?", (nome_original,)).fetchone()
    if not atual:
        flash("Modelo não encontrado.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    if nome_novo.lower() != nome_original.lower():
        duplicado = db.execute(
            "SELECT nome FROM modelos_gerador_mensagens WHERE LOWER(nome) = LOWER(?)",
            (nome_novo,),
        ).fetchone()
        if duplicado:
            flash("Já existe outro modelo com esse nome.", "erro")
            return redirect(url_for("gerador_mensagens_page"))
    db.execute(
        """
        UPDATE modelos_gerador_mensagens
        SET nome = ?, texto = ?, data_atualizacao = ?
        WHERE nome = ?
        """,
        (nome_novo, texto, agora_iso(), nome_original),
    )
    if nome_novo.casefold() != nome_original.casefold():
        registrar_modelo_excluido(db, "gerador", nome_original)
        reativar_modelo_excluido(db, "gerador", nome_novo)
    db.commit()
    flash("Modelo do gerador atualizado.", "ok")
    return redirect(url_for("gerador_mensagens_page"))


@app.route("/gerador-mensagens/modelos/excluir", methods=["POST"])
def excluir_modelo_gerador():
    db = get_db()
    nome = request.form.get("nome_modelo") or ""
    total = db.execute("SELECT COUNT(*) AS total FROM modelos_gerador_mensagens").fetchone()["total"]
    if total <= 1:
        flash("Mantenha pelo menos um modelo no gerador.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    excluido = db.execute("DELETE FROM modelos_gerador_mensagens WHERE nome = ?", (nome,))
    if not excluido.rowcount:
        flash("Modelo do gerador não encontrado.", "erro")
        return redirect(url_for("gerador_mensagens_page"))
    registrar_modelo_excluido(db, "gerador", nome)
    db.commit()
    flash("Modelo do gerador excluído.", "ok")
    return redirect(url_for("gerador_mensagens_page"))

@app.route("/proposta/<int:proposta_id>/financeiro", methods=["POST"])
def atualizar_financeiro(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    caiu = normalizar_sim_nao(request.form.get("valor_caiu_promotora"))
    sacado = normalizar_sim_nao(request.form.get("valor_sacado"))
    get_db().execute(
        "UPDATE propostas SET valor_caiu_promotora = ?, valor_sacado = ?, data_atualizacao = ? WHERE id = ?",
        (caiu, sacado, agora_iso(), proposta_id),
    )
    get_db().commit()
    registrar_historico(
        proposta_id,
        proposta["status"],
        proposta["status"],
        f"Controle financeiro atualizado: caiu na promotora {caiu}; sacado {sacado}",
    )
    flash("Controle financeiro atualizado.", "ok")
    return redirect(url_for("detalhe_proposta", proposta_id=proposta_id))


CAMPOS_CADASTRAIS_EDICAO = {
    "nome", "cpf", "nascimento", "nb_matricula", "especie", "tipo_cliente",
    "telefone", "endereco", "dados_bancarios",
}
CAMPOS_FINANCEIROS_REFIN_EDICAO = {
    "refin_troco": "troco",
    "refin_comissao_percentual": "comissao_percentual",
    "refin_comissao": "comissao",
}
CAMPOS_MOEDA_EDICAO = {"parcela_atual", "nova_parcela", "troco", "comissao", "refin_troco", "refin_comissao"}
CAMPOS_PERCENTUAL_EDICAO = {"comissao_percentual", "refin_comissao_percentual"}
CAMPOS_AUTOSALVAMENTO = CAMPOS_CADASTRAIS_EDICAO | CAMPOS_MOEDA_EDICAO | CAMPOS_PERCENTUAL_EDICAO | {
    "numero_proposta", "responsavel", "banco_atual", "banco_digitado", "produto", "promotora",
    "beneficio_bloqueado", "valor_caiu_promotora", "valor_sacado", "status", "margem_apos",
    "data_retorno", "observacoes",
}


def campos_edicao_proposta(dados: dict[str, Any]) -> dict[str, str]:
    return {
        campo: br_moeda(valor) if campo in CAMPOS_MOEDA_EDICAO
        else br_percentual(valor).rstrip("%") if campo in CAMPOS_PERCENTUAL_EDICAO
        else limpar_texto(valor)
        for campo, valor in dados.items() if campo in CAMPOS_AUTOSALVAMENTO
    }


@app.route("/proposta/<int:proposta_id>/editar", methods=["GET", "POST", "PATCH"])
def editar_proposta(proposta_id: int):
    automatico = request.method == "PATCH"
    salvando = automatico or request.method == "POST"
    if salvando:
        # Lê e atualiza a proposta sob a mesma transação, inclusive em duas abas.
        get_db().execute("BEGIN IMMEDIATE")
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        if automatico:
            return jsonify(erro="Proposta não encontrada."), 404
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))

    if salvando:
        origem = url_retorno_padrao()
        acao = request.form.get("acao")
        db = get_db()
        refin = None
        campos_resposta = set()
        if automatico:
            entrada = request.form.to_dict()
            entrada.pop("acao", None)
            entrada.pop("origem", None)
            if not entrada.keys() <= CAMPOS_AUTOSALVAMENTO:
                return jsonify(erro="Campo inválido para salvamento da proposta."), 400
            for campo in entrada.keys() & (CAMPOS_MOEDA_EDICAO | CAMPOS_PERCENTUAL_EDICAO):
                valor = re.sub(r"\s+", "", entrada[campo])
                valor = valor.replace("R$", "", 1) if campo in CAMPOS_MOEDA_EDICAO else valor.removesuffix("%")
                if valor and not re.fullmatch(r"[+-]?(?:(?:\d+|\d{1,3}(?:\.\d{3})+)(?:,\d+)?|\d+\.\d+)", valor):
                    return jsonify(erro="Informe um valor numérico válido."), 422
                entrada[campo] = valor

            base = dict(proposta)
            dados = dados_formulario(proposta, {**base, **entrada})
            if any(not math.isfinite(dados[campo]) for campo in entrada.keys() & (CAMPOS_MOEDA_EDICAO | CAMPOS_PERCENTUAL_EDICAO)):
                return jsonify(erro="Informe um valor numérico válido."), 422
            campos_refin = set(CAMPOS_FINANCEIROS_REFIN_EDICAO)
            if entrada.keys() & campos_refin and not produto_eh_portabilidade_com_refin(dados):
                return jsonify(erro="Os campos do refinanciamento estão indisponíveis para este produto."), 409
            campos_resposta = set(entrada)
            alteracoes = {campo: dados[campo] for campo in entrada if dados[campo] != base.get(campo)}
            if "produto" in alteracoes:
                campos_produto = {"status", "banco_atual", "nova_parcela", "margem_apos",
                                  "numero_port_vinculada", "numero_refin_vinculada"}
                alteracoes.update({campo: dados[campo] for campo in campos_produto if dados[campo] != base[campo]})
                campos_resposta.update(campos_produto)
            if alteracoes.keys() & {"cpf", "nb_matricula"}:
                cpf, nb = chave_cliente(dados["cpf"], dados["nb_matricula"])
                cliente = db.execute(
                    "SELECT * FROM clientes WHERE cpf = ? AND NORMALIZAR_MATRICULA(nb_matricula) = ?",
                    (cpf, nb),
                ).fetchone()
                if cliente:
                    alteracoes.update({campo: cliente[campo] for campo in CAMPOS_CADASTRAIS_EDICAO - entrada.keys()})
                if "nb_matricula" in alteracoes and "beneficio_bloqueado" not in entrada:
                    alteracoes["beneficio_bloqueado"] = beneficio_bloqueado_global(nb, dados["beneficio_bloqueado"])
                campos_resposta.update(alteracoes)
            dados = {**base, **alteracoes}
            sincronizar_refin = produto_eh_portabilidade_com_refin(dados) and bool(
                alteracoes.keys() & (CAMPOS_CADASTRAIS_EDICAO | campos_refin | {
                    "produto", "numero_proposta", "banco_digitado", "banco_atual", "promotora", "beneficio_bloqueado",
                })
            )
            if sincronizar_refin:
                refin = next(iter(buscar_propostas_vinculadas(proposta) or buscar_propostas_vinculadas(dados)), None)
                for campo, coluna in CAMPOS_FINANCEIROS_REFIN_EDICAO.items():
                    valor_atual = (refin[coluna] or 0) if refin else 0
                    dados[campo] = alteracoes.get(campo, valor_atual)
                campos_resposta.update(campos_refin)
            for campo in campos_refin:
                alteracoes.pop(campo, None)
            atualizar = bool(alteracoes) or (
                sincronizar_refin and any(
                    campo in entrada and (not refin or dados[campo] != (refin[coluna] or 0))
                    for campo, coluna in CAMPOS_FINANCEIROS_REFIN_EDICAO.items()
                )
            )
        else:
            dados = dados_formulario(proposta)
            alteracoes = {campo: valor for campo, valor in dados.items()
                          if campo not in CAMPOS_FINANCEIROS_REFIN_EDICAO and campo != "refin_numero_proposta"}
            sincronizar_refin = True
            atualizar = True

        if not dados["nome"]:
            if automatico:
                return jsonify(erro="Informe o nome do cliente."), 422
            flash("Informe o nome do cliente.", "erro")
            return render_template("editar_proposta.html", proposta={**dict(proposta), **dados}, status_por_funil=status_por_funil())

        status_anterior = proposta["status"]
        if atualizar:
            atualizado_em = agora_iso()
            atualizar_cliente = bool(alteracoes.keys() & CAMPOS_CADASTRAIS_EDICAO)
            if atualizar_cliente:
                alteracoes["cliente_id"] = salvar_cliente_dos_dados(dados)
            if "status" in alteracoes:
                alteracoes["data_encerramento"] = data_encerramento_para_status(
                    status_anterior, dados["status"], proposta["data_encerramento"],
                )
            alteracoes["data_atualizacao"] = atualizado_em
            atribuicoes = ", ".join(f"{campo} = ?" for campo in alteracoes)
            db.execute(f"UPDATE propostas SET {atribuicoes} WHERE id = ?", (*alteracoes.values(), proposta_id))
            if "beneficio_bloqueado" in alteracoes:
                sincronizar_beneficio_bloqueado(dados["nb_matricula"], dados["beneficio_bloqueado"], proposta_id, atualizado_em)
            if sincronizar_refin:
                refin_id, refin_criado, refin_status = sincronizar_refin_da_portabilidade(proposta_id, dados, atualizado_em)
                if refin_id:
                    registrar_historico(
                        refin_id, None if refin_criado else refin_status, refin_status,
                        "Dados do refinanciamento atualizados pela proposta unificada.", confirmar=False,
                    )
            if atualizar_cliente:
                sincronizar_dados_cadastrais_nas_propostas(alteracoes["cliente_id"], dados, atualizado_em)
            registrar_historico(
                proposta_id, status_anterior, dados["status"],
                "Status alterado na edição" if status_anterior != dados["status"] else "Dados da proposta atualizados",
                confirmar=False,
            )
            if dados["observacoes"] and dados["observacoes"] != limpar_texto(proposta["observacoes"]):
                registrar_anotacao(proposta_id, dados["observacoes"], confirmar=False)
        valores_salvos = {}
        if automatico and campos_resposta:
            proposta_salva = dict(buscar_proposta(proposta_id))
            valores_salvos = campos_edicao_proposta({
                campo: dados.get(campo) if campo in CAMPOS_FINANCEIROS_REFIN_EDICAO else proposta_salva.get(campo)
                for campo in campos_resposta
            })
        db.commit()
        if automatico and not acao:
            return jsonify(valores=valores_salvos)
        if not automatico and acao == "salvar_abrir_proxima" and urlsplit(origem).path == "/hoje":
            proxima = proxima_tarefa_hoje(origem, excluir_proposta_id=proposta_id)
            if proxima:
                flash("Proposta salva com sucesso.", "ok")
                return redirect(url_for("detalhe_proposta", proposta_id=proxima["id"], origem=origem))
            flash("Todas as tarefas da fila foram concluídas.", "ok")
            return redirect(url_interna_com_parametros(origem, "/hoje", destaque_proposta=proposta_id))
        flash("Proposta salva com sucesso.", "ok")
        destino = url_for("detalhe_proposta", proposta_id=proposta_id, origem=origem)
        if acao == "salvar_voltar":
            if urlsplit(origem).path in {"/funil", "/hoje"}:
                destino = url_interna_com_parametros(origem, "/propostas", destaque_proposta=proposta_id)
            else:
                destino = origem
        return jsonify(destino=destino) if automatico else redirect(destino)

    vinculadas = buscar_propostas_vinculadas(proposta)
    refin_vinculado = next((item for item in vinculadas if proposta_eh_refin_vinculado(item)), None)
    return render_template(
        "editar_proposta.html",
        proposta=proposta,
        refin_vinculado=refin_vinculado,
        STATUS_LIST=nomes_status(funil_da_proposta(proposta)),
        status_por_funil=status_por_funil(),
        salvamento_automatico=True,
    )




def mapear_status_encerradas(rotulo: str) -> dict[str, str] | None:
    mapa = {
        "Pago - falta cair na promotora": {"status": "Pago", "valor_caiu_promotora": "NÃO", "valor_sacado": "NÃO"},
        "Pago - disponível para saque": {"status": "Pago", "valor_caiu_promotora": "SIM", "valor_sacado": "NÃO"},
        "Pago - já sacado": {"status": "Pago", "valor_caiu_promotora": "SIM", "valor_sacado": "SIM"},
        "Perdido / Cancelado": {"status": "Perdido / Cancelado", "valor_caiu_promotora": "NÃO", "valor_sacado": "NÃO"},
    }
    return mapa.get(rotulo)


@app.route("/proposta/<int:proposta_id>/status", methods=["POST"])
def mudar_status(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"
    if not proposta:
        if is_fetch:
            return resposta_status_json(False, "Proposta não encontrada.", proposta_id=proposta_id, status_http=404)
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))
    novo_status = limpar_texto(request.form.get("status"))
    funil_proposta = funil_da_proposta(proposta)
    observacao = limpar_texto(request.form.get("observacao")) or "Status atualizado"
    origem = limpar_texto(request.form.get("origem")) or "index"
    status_anterior = proposta["status"]

    dados_encerrada = mapear_status_encerradas(novo_status)
    if dados_encerrada:
        status_final = dados_encerrada["status"]
        caiu = dados_encerrada["valor_caiu_promotora"]
        sacado = dados_encerrada["valor_sacado"]
        mudou_algo = (
            status_final != proposta["status"]
            or caiu != (proposta["valor_caiu_promotora"] or "NÃO")
            or sacado != (proposta["valor_sacado"] or "NÃO")
        )
        if mudou_algo:
            data_encerramento = data_encerramento_para_status(
                proposta["status"],
                status_final,
                proposta["data_encerramento"] if "data_encerramento" in proposta.keys() else None,
            )
            get_db().execute(
                """
                UPDATE propostas
                SET status = ?, valor_caiu_promotora = ?, valor_sacado = ?, data_atualizacao = ?, data_encerramento = ?
                WHERE id = ?
                """,
                (status_final, caiu, sacado, agora_iso(), data_encerramento, proposta_id),
            )
            get_db().commit()
            registrar_historico(proposta_id, proposta["status"], status_final, observacao)
        if is_fetch:
            return resposta_status_json(
                True,
                "Proposta movida com sucesso",
                proposta_id=proposta_id,
                etapa_origem=status_anterior,
                etapa_destino=status_final,
            )
        flash("Situação da encerrada atualizada.", "ok")
    else:
        if not status_valido(novo_status, funil_proposta):
            if is_fetch:
                return resposta_status_json(False, "Status inválido.", proposta_id=proposta_id, status_http=400)
            flash("Status inválido.", "erro")
            return redirect(request.referrer or url_for("index"))
        if novo_status != proposta["status"]:
            data_encerramento = data_encerramento_para_status(
                proposta["status"],
                novo_status,
                proposta["data_encerramento"] if "data_encerramento" in proposta.keys() else None,
            )
            get_db().execute(
                "UPDATE propostas SET status = ?, data_atualizacao = ?, data_encerramento = ? WHERE id = ?",
                (novo_status, agora_iso(), data_encerramento, proposta_id),
            )
            get_db().commit()
            registrar_historico(proposta_id, proposta["status"], novo_status, observacao)
            if is_fetch:
                return resposta_status_json(
                    True,
                    "Proposta movida com sucesso",
                    proposta_id=proposta_id,
                    etapa_origem=status_anterior,
                    etapa_destino=novo_status,
                )
            flash("Status atualizado.", "ok")
        elif is_fetch:
            return resposta_status_json(
                True,
                "Proposta já estava nesta etapa",
                proposta_id=proposta_id,
                etapa_origem=status_anterior,
                etapa_destino=novo_status,
            )
    if origem == "funil":
        return redirect(url_for("funil", funil=funil_proposta))
    if origem == "encerradas":
        return redirect(url_for("encerradas", funil=funil_proposta))
    if origem == "vendedor":
        return redirect(url_for("vendedor"))
    if origem == "administrativo":
        return redirect(url_for("administrativo"))
    return redirect(request.referrer or url_for("index"))




@app.route("/proposta/<int:proposta_id>/financeiro-rapido", methods=["POST"])
def atualizar_financeiro_rapido(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    is_fetch = request.headers.get("X-Requested-With") == "fetch"
    if not proposta:
        if is_fetch:
            return jsonify({"success": False, "message": "Proposta não encontrada."}), 404
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("encerradas"))

    total_informado = request.form.get("total_comissao")
    if total_informado is not None:
        valor = float(proposta["troco"] or 0)
        todas_propostas = get_db().execute("SELECT * FROM propostas").fetchall()
        comissao_refin_vinculado = sum(
            float(refin["comissao"] or 0)
            for refin in refins_ativos_vinculados(proposta, todas_propostas)
        )
        total_comissao = round(parse_moeda(total_informado), 2)
        if total_comissao < comissao_refin_vinculado:
            mensagem = (
                f"A comissão total não pode ser menor que a comissão do refin vinculado "
                f"({br_moeda(comissao_refin_vinculado)})."
            )
            if is_fetch:
                return jsonify({"success": False, "message": mensagem}), 422
            flash(mensagem, "erro")
            return redirect(request.form.get("next") or url_for("encerradas"))
        comissao = round(total_comissao - comissao_refin_vinculado, 2)
    else:
        # Mantém compatibilidade com chamadas antigas do endpoint.
        valor = parse_moeda(request.form.get("troco"))
        comissao = parse_moeda(request.form.get("comissao"))
        comissao_refin_vinculado = 0.0
        total_comissao = round(comissao, 2)

    percentual = round((comissao / valor) * 100, 4) if valor > 0 and comissao > 0 else 0.0

    get_db().execute(
        """
        UPDATE propostas
        SET troco = ?, comissao = ?, comissao_percentual = ?, data_atualizacao = ?
        WHERE id = ?
        """,
        (valor, comissao, percentual, agora_iso(), proposta_id),
    )
    get_db().commit()
    registro_ajustado = (
        "a Portabilidade"
        if produto_eh_portabilidade_com_refin(proposta)
        else "a proposta"
    )
    registrar_historico(
        proposta_id,
        proposta["status"],
        proposta["status"],
        (
            f"Comissão total atualizada em Encerradas para {br_moeda(total_comissao)}; "
            f"comissão de {registro_ajustado} ajustada para {br_moeda(comissao)}."
            if total_informado is not None
            else f"Valor/comissão atualizados em Encerradas. Percentual calculado: {percentual:.2f}%"
        ),
    )
    if is_fetch:
        return jsonify({
            "success": True,
            "message": "Comissão total atualizada.",
            "proposta_id": proposta_id,
            "troco": br_moeda(valor),
            "comissao": br_moeda(comissao),
            "comissao_percentual": br_percentual(percentual),
            "comissao_numero": comissao,
            "comissao_total": br_moeda(total_comissao),
            "comissao_total_numero": total_comissao,
        })
    flash("Valor e comissão atualizados.", "ok")
    return redirect(request.form.get("next") or url_for("encerradas"))


@app.route("/proposta/<int:proposta_id>/excluir", methods=["POST"])
def excluir_proposta(proposta_id: int):
    proposta = buscar_proposta(proposta_id)
    if not proposta:
        flash("Proposta não encontrada.", "erro")
        return redirect(url_for("index"))

    db = get_db()
    vinculadas = buscar_propostas_vinculadas(proposta)
    ids_para_excluir = sorted({proposta_id, *(item["id"] for item in vinculadas)})
    marcadores = ",".join("?" for _ in ids_para_excluir)
    excluir_par = len(ids_para_excluir) > 1
    registrar_notificacao_importante(
        proposta_id=None,
        proposta_nome=proposta["nome"],
        proposta_numero=proposta["numero_proposta"],
        tipo="lead_excluido",
        titulo="Operação excluída" if excluir_par else "Lead excluído",
        mensagem=(
            f"Portabilidade + Refinanciamento de {proposta['nome']} foram removidos do CRM."
            if excluir_par else f"{proposta['nome']} foi removido do CRM."
        ),
    )

    # Remove registros relacionados mesmo quando o SQLite antigo não estiver com cascade ativo.
    db.execute(f"DELETE FROM anexos WHERE proposta_id IN ({marcadores})", ids_para_excluir)
    db.execute(f"DELETE FROM anotacoes WHERE proposta_id IN ({marcadores})", ids_para_excluir)
    db.execute(f"DELETE FROM historico WHERE proposta_id IN ({marcadores})", ids_para_excluir)
    db.execute(f"DELETE FROM propostas WHERE id IN ({marcadores})", ids_para_excluir)
    db.commit()

    flash(
        (
            "Portabilidade + Refinanciamento excluídos; os documentos foram mantidos na pasta."
            if excluir_par
            else "Lead/proposta excluído; os documentos foram mantidos na pasta."
        ),
        "ok",
    )

    destino = request.form.get("next") or url_for("index")
    return redirect(destino)


def renderizar_funil(
    status_visiveis: list[str],
    titulo: str,
    subtitulo: str,
    modulo: str,
    mes: str = "",
    funil: str = FUNIL_PADRAO,
):
    funil = normalizar_funil(funil)
    if not status_visiveis:
        status_visiveis = status_ativos(funil)
    propostas = buscar_propostas_funil(mes, funil)
    por_status, totais_status = agrupar_cards_funil(propostas, status_visiveis)
    return render_template(
        "funil.html",
        por_status=por_status,
        totais_status=totais_status,
        status_opcoes=nomes_status(funil),
        titulo=titulo,
        subtitulo=subtitulo,
        modulo=modulo,
        mes=mes,
        funil=funil,
        funil_info=FUNIS[funil],
    )


@app.route("/funil")
def funil():
    mes = limpar_texto(request.args.get("mes"))
    funil_selecionado = funil_atual()
    titulo = "Funil em andamento" if funil_selecionado == FUNIL_PADRAO else FUNIS[funil_selecionado]["nome"]
    return renderizar_funil(
        status_ativos(funil_selecionado),
        titulo,
        "Mostra apenas propostas abertas. Pagas e perdidas ficam no menu Encerradas.",
        "geral",
        mes,
        funil_selecionado,
    )


def normalizar_status_tarefa(valor: Any) -> str:
    status = limpar_texto(valor).lower()
    return status if status in TAREFA_STATUS else "pendente"


def normalizar_prioridade_tarefa(valor: Any) -> str:
    prioridade = limpar_texto(valor).lower()
    return prioridade if prioridade in TAREFA_PRIORIDADES else "normal"


def normalizar_categoria_tarefa(valor: Any) -> str:
    categoria = limpar_texto(valor)
    return categoria if categoria in TAREFA_CATEGORIAS else "Outro"


def normalizar_horario(valor: Any) -> str:
    texto = limpar_texto(valor)
    if not texto:
        return ""
    try:
        return datetime.strptime(texto[:5], "%H:%M").strftime("%H:%M")
    except ValueError:
        return ""


def tarefa_vazia(proposta: sqlite3.Row | None = None) -> dict[str, Any]:
    return {
        "titulo": "",
        "descricao": "",
        "data_tarefa": hoje_iso(),
        "horario": "",
        "prioridade": "normal",
        "status": "pendente",
        "categoria": "Retorno",
        "notificar": 1 if agenda_notificar_padrao() else 0,
        "proposta_id": proposta["id"] if proposta else "",
    }


def buscar_tarefa(tarefa_id: int) -> sqlite3.Row | None:
    return get_db().execute(
        """
        SELECT t.*, p.nome AS proposta_nome, p.cpf AS proposta_cpf, p.telefone AS proposta_telefone,
               p.numero_proposta AS proposta_numero, p.status AS proposta_status
        FROM tarefas t
        LEFT JOIN propostas p ON p.id = t.proposta_id
        WHERE t.id = ?
        """,
        (tarefa_id,),
    ).fetchone()


def dados_formulario_tarefa() -> tuple[dict[str, Any], list[str]]:
    titulo = limpar_texto(request.form.get("titulo"))
    data_tarefa = parse_data_iso(request.form.get("data_tarefa"))
    prioridade = normalizar_prioridade_tarefa(request.form.get("prioridade"))
    status = normalizar_status_tarefa(request.form.get("status"))
    categoria = normalizar_categoria_tarefa(request.form.get("categoria"))
    proposta_id_txt = limpar_texto(request.form.get("proposta_id"))
    proposta_id = int(proposta_id_txt) if proposta_id_txt.isdigit() else None
    notificar = 1 if request.form.get("notificar") == "1" else 0
    erros = []
    if not titulo:
        erros.append("Informe o título da tarefa.")
    if not data_tarefa:
        erros.append("Informe uma data válida.")
    if notificar and not normalizar_horario(request.form.get("horario")):
        erros.append("Informe um horário para gerar a notificação.")
    if proposta_id and not buscar_proposta(proposta_id):
        erros.append("A proposta vinculada não foi encontrada.")
        proposta_id = None
    return {
        "titulo": titulo,
        "descricao": limpar_texto(request.form.get("descricao")),
        "data_tarefa": data_tarefa or hoje_iso(),
        "horario": normalizar_horario(request.form.get("horario")),
        "prioridade": prioridade,
        "status": status,
        "categoria": categoria,
        "proposta_id": proposta_id,
        "notificar": notificar,
    }, erros


def filtros_agenda_de_args(args: Any) -> dict[str, str]:
    return {
        "data": parse_data_iso(args.get("agenda_data")) if args.get("agenda_data") else "",
        "status": normalizar_status_tarefa(args.get("agenda_status")) if args.get("agenda_status") else "",
        "prioridade": normalizar_prioridade_tarefa(args.get("agenda_prioridade")) if args.get("agenda_prioridade") else "",
        "categoria": normalizar_categoria_tarefa(args.get("agenda_categoria")) if args.get("agenda_categoria") else "",
        "vinculo": limpar_texto(args.get("agenda_vinculo")),
    }


def prioridade_ordem_sql() -> str:
    return "CASE prioridade WHEN 'alta' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END"


def carregar_tarefas_agenda(filtros: dict[str, str]) -> list[sqlite3.Row]:
    where = []
    params: list[Any] = []
    if filtros["data"]:
        where.append("t.data_tarefa = ?")
        params.append(filtros["data"])
    if filtros["status"]:
        where.append("t.status = ?")
        params.append(filtros["status"])
    if filtros["prioridade"]:
        where.append("t.prioridade = ?")
        params.append(filtros["prioridade"])
    if filtros["categoria"]:
        where.append("t.categoria = ?")
        params.append(filtros["categoria"])
    if filtros["vinculo"] == "com_proposta":
        where.append("t.proposta_id IS NOT NULL")
    if filtros["vinculo"] == "sem_proposta":
        where.append("t.proposta_id IS NULL")
    filtro_tarefa_vendedora, parametros_tarefa_vendedora = filtro_sql_tarefa_vendedora()
    if parametros_tarefa_vendedora:
        # Compromissos sem proposta continuam compartilhados; os vinculados
        # acompanham a vendedora responsável pela proposta.
        where.append(filtro_tarefa_vendedora)
        params.extend(parametros_tarefa_vendedora)
    sql = "WHERE " + " AND ".join(where) if where else ""
    return get_db().execute(
        f"""
        SELECT t.*, p.nome AS proposta_nome, p.cpf AS proposta_cpf, p.telefone AS proposta_telefone,
               p.numero_proposta AS proposta_numero, p.status AS proposta_status
        FROM tarefas t
        LEFT JOIN propostas p ON p.id = t.proposta_id
        {sql}
        ORDER BY {prioridade_ordem_sql()}, COALESCE(NULLIF(t.horario, ''), '99:99') ASC, t.data_tarefa ASC, t.id ASC
        """,
        params,
    ).fetchall()


def tarefas_vinculadas_pendentes(proposta_id: int) -> list[sqlite3.Row]:
    return get_db().execute(
        f"""
        SELECT *
        FROM tarefas
        WHERE proposta_id = ?
          AND status IN ('pendente', 'adiada')
        ORDER BY data_tarefa ASC, {prioridade_ordem_sql()}, COALESCE(NULLIF(horario, ''), '99:99') ASC, id ASC
        """,
        (proposta_id,),
    ).fetchall()


def contexto_agenda(filtros: dict[str, str]) -> dict[str, Any]:
    hoje_data = hoje_iso()
    tarefas = carregar_tarefas_agenda(filtros)
    ativas = [tarefa for tarefa in tarefas if tarefa["status"] in ("pendente", "adiada")]
    concluidas_hoje = [
        tarefa for tarefa in tarefas
        if tarefa["status"] == "concluida" and limpar_texto(tarefa["concluido_em"])[:10] == hoje_data
    ]
    secoes = [
        {
            "key": "agenda_atrasadas",
            "titulo": "Atrasadas",
            "vazia": "Nenhuma tarefa manual atrasada.",
            "tarefas": [tarefa for tarefa in ativas if tarefa["data_tarefa"] < hoje_data],
        },
        {
            "key": "agenda_hoje",
            "titulo": "Hoje",
            "vazia": "Nenhuma tarefa manual para hoje.",
            "tarefas": [tarefa for tarefa in ativas if tarefa["data_tarefa"] == hoje_data],
        },
        {
            "key": "agenda_proximas",
            "titulo": "Próximas",
            "vazia": "Nenhuma próxima tarefa manual.",
            "tarefas": [tarefa for tarefa in ativas if tarefa["data_tarefa"] > hoje_data],
        },
        {
            "key": "agenda_concluidas",
            "titulo": "Concluídas hoje",
            "vazia": "Nenhuma tarefa concluída hoje.",
            "tarefas": concluidas_hoje,
        },
    ]
    contadores = {
        "atrasadas": len(secoes[0]["tarefas"]),
        "hoje": len(secoes[1]["tarefas"]),
        "proximas": len(secoes[2]["tarefas"]),
        "concluidas_hoje": len(concluidas_hoje),
    }
    return {
        "agenda_secoes": secoes,
        "agenda_contadores": contadores,
        "agenda_filtros": filtros,
    }


def mes_agenda_de_args(args: Any) -> date:
    """Retorna o primeiro dia do mês solicitado, com fallback para o atual."""
    valor = limpar_texto(args.get("mes"))
    try:
        return datetime.strptime(valor, "%Y-%m").date().replace(day=1)
    except ValueError:
        return date.today().replace(day=1)


def carregar_retornos_agenda(inicio: date, fim: date) -> list[sqlite3.Row]:
    """Retorna uma previsão por operação, sem duplicar portabilidade + refin.

    A coluna ``ja_atuado`` marca o retorno quando a proposta já passou por
    "Aguardando CIP" e hoje está em outra etapa do funil.
    """
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora("p")
    return get_db().execute(
        f"""
        SELECT p.id, p.nome, p.data_retorno, p.proxima_acao, p.status,
               CASE
                   WHEN p.status <> 'Aguardando CIP' AND EXISTS (
                       SELECT 1 FROM historico h
                       WHERE h.proposta_id = p.id
                         AND h.status_anterior = 'Aguardando CIP'
                         AND COALESCE(h.status_novo, '') <> 'Aguardando CIP'
                   ) THEN 1
                   ELSE 0
               END AS ja_atuado
        FROM propostas p
        WHERE p.data_retorno >= ? AND p.data_retorno < ?
          AND p.status NOT IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND {filtro_vendedora}
          AND NOT (
              UPPER(TRIM(COALESCE(p.produto, ''))) = 'REFINANCIAMENTO'
              AND COALESCE(TRIM(p.numero_port_vinculada), '') <> ''
              AND EXISTS (
                  SELECT 1
                  FROM propostas port
                  WHERE port.id <> p.id
                    AND UPPER(TRIM(COALESCE(port.numero_proposta, ''))) = UPPER(TRIM(p.numero_port_vinculada))
                    AND COALESCE(TRIM(port.data_retorno), '') <> ''
                    AND port.status NOT IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
              )
          )
        ORDER BY p.data_retorno, p.nome, p.id
        """,
        (inicio.isoformat(), fim.isoformat(), *parametros_vendedora),
    ).fetchall()


def contexto_calendario(mes: date) -> dict[str, Any]:
    """Monta os eventos mensais sem criar retornos duplicados no banco."""
    if mes.month == 12:
        proximo_mes = mes.replace(year=mes.year + 1, month=1)
    else:
        proximo_mes = mes.replace(month=mes.month + 1)
    mes_anterior = (mes - timedelta(days=1)).replace(day=1)
    filtro_tarefa_vendedora, parametros_tarefa_vendedora = filtro_sql_tarefa_vendedora()
    tarefas = get_db().execute(
        f"""SELECT t.*, p.nome AS proposta_nome FROM tarefas t
           LEFT JOIN propostas p ON p.id = t.proposta_id
           WHERE t.data_tarefa >= ? AND t.data_tarefa < ? AND {filtro_tarefa_vendedora}
           ORDER BY COALESCE(NULLIF(t.horario, ''), '99:99'), t.id""",
        (mes.isoformat(), proximo_mes.isoformat(), *parametros_tarefa_vendedora),
    ).fetchall()
    retornos = carregar_retornos_agenda(mes, proximo_mes)
    eventos_por_data: dict[str, list[dict[str, Any]]] = {}
    for tarefa in tarefas:
        eventos_por_data.setdefault(tarefa["data_tarefa"], []).append({
            "tipo": "tarefa", "id": tarefa["id"], "titulo": tarefa["titulo"],
            "horario": tarefa["horario"], "prioridade": tarefa["prioridade"],
            "status": tarefa["status"], "proposta_nome": tarefa["proposta_nome"],
        })
    for retorno in retornos:
        eventos_por_data.setdefault(retorno["data_retorno"][:10], []).append({
            "tipo": "retorno", "id": retorno["id"],
            "titulo": retorno["proxima_acao"] or "Retorno programado",
            "horario": "", "prioridade": "normal", "status": retorno["status"],
            "proposta_nome": retorno["nome"], "ja_atuado": bool(retorno["ja_atuado"]),
        })
    semanas = []
    for semana in calendar.Calendar(firstweekday=6).monthdatescalendar(mes.year, mes.month):
        semanas.append([{
            "data": dia.isoformat(), "numero": dia.day, "do_mes": dia.month == mes.month,
            "hoje": dia.isoformat() == hoje_iso(), "eventos": eventos_por_data.get(dia.isoformat(), []),
        } for dia in semana])
    meses_pt = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro")
    return {
        "semanas_calendario": semanas, "mes_agenda": mes.strftime("%Y-%m"),
        "mes_anterior": mes_anterior.strftime("%Y-%m"), "proximo_mes": proximo_mes.strftime("%Y-%m"),
        "titulo_mes_agenda": f"{meses_pt[mes.month - 1].capitalize()} de {mes.year}",
        "total_tarefas_mes": len(tarefas), "total_retornos_mes": len(retornos),
    }


def data_agenda_de_args(args: Any) -> date:
    valor = limpar_texto(args.get("data"))
    try:
        return datetime.strptime(valor, "%Y-%m-%d").date()
    except ValueError:
        return date.today()


def contexto_semana_agenda(referencia: date) -> dict[str, Any]:
    """Monta a visão semanal da Agenda, de domingo a sábado."""
    inicio = referencia - timedelta(days=(referencia.weekday() + 1) % 7)
    fim = inicio + timedelta(days=7)
    filtro_tarefa_vendedora, parametros_tarefa_vendedora = filtro_sql_tarefa_vendedora()
    tarefas = get_db().execute(
        f"""SELECT t.*, p.nome AS proposta_nome FROM tarefas t
           LEFT JOIN propostas p ON p.id = t.proposta_id
           WHERE t.data_tarefa >= ? AND t.data_tarefa < ? AND {filtro_tarefa_vendedora}
           ORDER BY t.data_tarefa, COALESCE(NULLIF(t.horario, ''), '99:99'), t.id""",
        (inicio.isoformat(), fim.isoformat(), *parametros_tarefa_vendedora),
    ).fetchall()
    retornos = carregar_retornos_agenda(inicio, fim)
    eventos_horarios: dict[str, list[dict[str, Any]]] = {}
    eventos_dia_inteiro: dict[str, list[dict[str, Any]]] = {}
    for tarefa in tarefas:
        evento = {
            "tipo": "tarefa", "id": tarefa["id"], "titulo": tarefa["titulo"], "horario": tarefa["horario"],
            "prioridade": tarefa["prioridade"], "status": tarefa["status"], "proposta_nome": tarefa["proposta_nome"],
        }
        try:
            horario_tarefa = datetime.strptime(tarefa["horario"] or "", "%H:%M")
            evento["minuto"] = horario_tarefa.hour * 60 + horario_tarefa.minute
            evento["top"] = max(0, round((evento["minuto"] - 420) * 64 / 60))
            eventos_horarios.setdefault(tarefa["data_tarefa"], []).append(evento)
        except ValueError:
            eventos_dia_inteiro.setdefault(tarefa["data_tarefa"], []).append(evento)
    for retorno in retornos:
        eventos_dia_inteiro.setdefault(retorno["data_retorno"][:10], []).append({
            "tipo": "retorno", "id": retorno["id"], "titulo": retorno["proxima_acao"] or "Retorno programado",
            "horario": "", "prioridade": "normal", "status": retorno["status"], "proposta_nome": retorno["nome"],
            "ja_atuado": bool(retorno["ja_atuado"]),
        })
    nomes = ("Dom", "Seg", "Ter", "Qua", "Qui", "Sex", "Sáb")
    dias = []
    for indice in range(7):
        dia = inicio + timedelta(days=indice)
        chave = dia.isoformat()
        dias.append({
            "data": chave, "nome": nomes[indice], "numero": dia.day, "hoje": dia == date.today(),
            "eventos_dia_inteiro": eventos_dia_inteiro.get(chave, []),
            "eventos_horarios": eventos_horarios.get(chave, []),
        })
    titulo = f"{inicio.strftime('%d/%m')} a {(fim - timedelta(days=1)).strftime('%d/%m/%Y')}"
    return {
        "dias_semana": dias, "semana_anterior": (inicio - timedelta(days=7)).isoformat(),
        "proxima_semana": (inicio + timedelta(days=7)).isoformat(), "data_semana": referencia.isoformat(),
        "titulo_semana_agenda": titulo, "total_tarefas_semana": len(tarefas), "total_retornos_semana": len(retornos),
        "horas_semana": list(range(7, 21)),
    }


def tarefa_json(tarefa_id: int, mensagem: str) -> dict[str, Any]:
    tarefa = buscar_tarefa(tarefa_id)
    alerta_agenda = agenda_alerta_info()
    return {
        "success": True,
        "message": mensagem,
        "tarefa_id": tarefa_id,
        "status": tarefa["status"] if tarefa else "",
        "data_tarefa": tarefa["data_tarefa"] if tarefa else "",
        "concluido_em": tarefa["concluido_em"] if tarefa else "",
        "agenda_alerta_ativo": alerta_agenda["ativo"],
        "agenda_alerta_total": alerta_agenda["total"],
    }


def resposta_tarefa(tarefa_id: int, mensagem: str, destino: str | None = None):
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(tarefa_json(tarefa_id, mensagem))
    flash(mensagem, "ok")
    return redirect(url_interna_segura(destino or request.form.get("next") or request.referrer, "/hoje"))


@app.route("/api/agenda/lembretes")
def lembretes_agenda():
    """Entrega uma vez os lembretes já vencidos para o navegador ativo."""
    lembretes = get_db().execute(
        """SELECT t.id, t.titulo, t.descricao, t.data_tarefa, t.horario, p.nome AS proposta_nome
           FROM tarefas t LEFT JOIN propostas p ON p.id = t.proposta_id
           WHERE t.notificar = 1 AND t.notificado_em IS NULL
             AND t.status IN ('pendente', 'adiada') AND COALESCE(t.horario, '') <> ''
             AND datetime(t.data_tarefa || ' ' || t.horario) <= datetime(?)
           ORDER BY t.data_tarefa, t.horario, t.id""",
        (agora_iso(),),
    ).fetchall()
    alerta_agenda = agenda_alerta_info()
    return jsonify({
        "lembretes": [dict(item) for item in lembretes],
        "agenda_alerta_ativo": alerta_agenda["ativo"],
        "agenda_alerta_total": alerta_agenda["total"],
        "agenda_antecedencia_minutos": alerta_agenda["antecedencia_minutos"],
    })


@app.route("/api/agenda/lembretes/confirmar", methods=["POST"])
def confirmar_lembretes_agenda():
    dados = request.get_json(silent=True) or {}
    ids = [int(item) for item in dados.get("ids", []) if str(item).isdigit()]
    if ids:
        marcadores = ",".join("?" for _ in ids)
        get_db().execute(
            f"UPDATE tarefas SET notificado_em = ?, atualizado_em = ? WHERE id IN ({marcadores})",
            [agora_iso(), agora_iso(), *ids],
        )
        get_db().commit()
    return jsonify({"success": True})


def data_retorno_curta(proposta: sqlite3.Row) -> str:
    return limpar_texto(proposta["data_retorno"])[:10]


def data_operacional(valor: Any) -> date | None:
    texto = limpar_texto(valor)
    if not texto:
        return None
    for formato in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(texto[:19], formato).date()
        except ValueError:
            continue
    return None


def dias_desde(valor: Any) -> int | None:
    data = data_operacional(valor)
    if not data:
        return None
    return max(0, (date.today() - data).days)


def data_mais_recente(*valores: Any) -> str:
    datas = []
    for valor in valores:
        data = data_operacional(valor)
        if data:
            datas.append((data, limpar_texto(valor)))
    if not datas:
        return ""
    return max(datas, key=lambda item: item[0])[1]


def texto_dias_operacionais(dias: int | None) -> str:
    if dias is None:
        return "Sem registro"
    if dias == 0:
        return "Hoje"
    if dias == 1:
        return "Ontem"
    return f"{dias} dias"


def interacao_hoje(proposta: sqlite3.Row | dict[str, Any]) -> bool:
    return dias_desde(proposta.get("ultima_interacao_data") if isinstance(proposta, dict) else None) == 0


def carregar_propostas_abertas_hoje() -> list[sqlite3.Row]:
    status_visiveis = status_ativos()
    placeholders = ",".join("?" for _ in status_visiveis)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    return get_db().execute(
        f"""
        SELECT * FROM propostas
        WHERE status IN ({placeholders}) AND {filtro_vendedora}
        ORDER BY
            CASE WHEN COALESCE(data_retorno, '') = '' THEN 1 ELSE 0 END,
            data_retorno ASC,
            data_atualizacao ASC,
            id ASC
        """,
        (*status_visiveis, *parametros_vendedora),
    ).fetchall()


def carregar_propostas_operacao() -> list[dict[str, Any]]:
    status_visiveis = status_ativos()
    placeholders = ",".join("?" for _ in status_visiveis)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    rows = get_db().execute(
        f"""
        SELECT p.*,
               (
                   SELECT MAX(h.data_hora)
                   FROM historico h
                   WHERE h.proposta_id = p.id
                     AND h.status_novo = p.status
               ) AS data_entrada_etapa,
               (
                   SELECT MAX(a.data_hora)
                   FROM anotacoes a
                   WHERE a.proposta_id = p.id
               ) AS ultima_anotacao,
               (
                   SELECT MAX(h.data_hora)
                   FROM historico h
                   WHERE h.proposta_id = p.id
               ) AS ultimo_historico
        FROM propostas p
        WHERE p.status IN ({placeholders}) AND {filtro_vendedora}
        """,
        (*status_visiveis, *parametros_vendedora),
    ).fetchall()
    propostas = [preparar_proposta_operacao(row) for row in rows]
    return sorted(
        propostas,
        key=lambda p: (
            -int(p.get("dias_sem_interacao") or 0),
            -int(p.get("dias_etapa") or 0),
            limpar_texto(p.get("nome")),
            int(p.get("id") or 0),
        ),
    )


def preparar_proposta_operacao(row: sqlite3.Row) -> dict[str, Any]:
    proposta = dict(row)
    entrada_etapa = (
        proposta.get("data_entrada_etapa")
        or proposta.get("data_criacao")
        or proposta.get("data_atualizacao")
    )
    ultima_interacao = data_mais_recente(
        proposta.get("ultima_anotacao"),
        proposta.get("ultimo_historico"),
        proposta.get("data_verificacao"),
        proposta.get("data_atualizacao"),
        proposta.get("data_criacao"),
    )
    dias_etapa = dias_desde(entrada_etapa)
    dias_interacao = dias_desde(ultima_interacao)
    proposta["dias_etapa"] = dias_etapa if dias_etapa is not None else 0
    proposta["dias_sem_interacao"] = dias_interacao if dias_interacao is not None else 0
    proposta["entrada_etapa_data"] = entrada_etapa
    proposta["ultima_interacao_data"] = ultima_interacao
    proposta["ultima_interacao_texto"] = texto_dias_operacionais(dias_interacao)
    proposta["dias_etapa_texto"] = texto_dias_operacionais(dias_etapa)
    proposta["banco_operacao"] = banco_digitado_exibicao(proposta) or limpar_texto(proposta.get("banco_atual")) or "-"
    return proposta


def filtros_hoje_de_args(args: Any) -> dict[str, str]:
    return {
        "tipo_tarefa": limpar_texto(args.get("tipo_tarefa")),
        "etapa": limpar_texto(args.get("etapa")),
        "banco": limpar_texto(args.get("banco")),
        "verificacao": limpar_texto(args.get("verificacao")),
    }


def filtros_hoje_de_url(origem: Any) -> dict[str, str]:
    partes = urlsplit(url_interna_segura(origem, "/hoje"))
    return filtros_hoje_de_args(dict(parse_qsl(partes.query, keep_blank_values=True)))


def aplicar_filtros_hoje(propostas: list[sqlite3.Row], filtros: dict[str, str]) -> list[sqlite3.Row]:
    filtradas = []
    for proposta in propostas:
        banco = proposta.get("banco_operacao") if isinstance(proposta, dict) else banco_digitado_exibicao(proposta) or limpar_texto(proposta["banco_atual"])
        contato_hoje = interacao_hoje(proposta) if isinstance(proposta, dict) else verificado_hoje(proposta)
        if filtros["etapa"] and proposta["status"] != filtros["etapa"]:
            continue
        if filtros["banco"] and banco != filtros["banco"]:
            continue
        if filtros["verificacao"] == "pendente" and contato_hoje:
            continue
        if filtros["verificacao"] == "verificada" and not contato_hoje:
            continue
        filtradas.append(proposta)
    return filtradas


def classificar_bloco_operacao(proposta: dict[str, Any]) -> str:
    status = limpar_texto(proposta.get("status"))
    if int(proposta.get("dias_sem_interacao") or 0) >= DIAS_PARADA_OPERACIONAL:
        return "paradas"
    if status == "Aguardando CIP":
        return "cip"
    if status == "Aguardando Averbação":
        return "averbacao"
    if status == "Aguardando Pagamento":
        return "pagamento"
    if status == "Aguardando Reapresentação":
        return "reapresentacao"
    if normalizar_sim_nao(proposta.get("beneficio_bloqueado")) == "SIM":
        return "bloqueado"
    return "acompanhamento"


def indicadores_bloco(propostas: list[dict[str, Any]]) -> dict[str, Any]:
    tempos = [int(proposta.get("dias_etapa") or 0) for proposta in propostas]
    media = round(sum(tempos) / len(tempos), 1) if tempos else 0
    return {
        "quantidade": len(propostas),
        "tempo_medio": media,
        "maior_tempo": max(tempos, default=0),
    }


def secoes_hoje(propostas: list[dict[str, Any]], filtros: dict[str, str], motivos_atencao: dict[int, list[str]] | None = None) -> list[dict[str, Any]]:
    agrupadas = {key: [] for key in TAREFAS_HOJE_PRIORIDADE}
    for proposta in propostas:
        agrupadas[classificar_bloco_operacao(proposta)].append(proposta)

    secoes = []
    for key in TAREFAS_HOJE_PRIORIDADE:
        info = TAREFAS_HOJE_INFO[key]
        propostas_bloco = agrupadas[key]
        if not propostas_bloco and filtros["tipo_tarefa"] != key:
            continue
        secoes.append({
            "key": key,
            "titulo": info["titulo"],
            "vazia": info["vazia"],
            "propostas": propostas_bloco,
            "indicadores": indicadores_bloco(propostas_bloco),
        })
    if filtros["tipo_tarefa"]:
        return [secao for secao in secoes if secao["key"] == filtros["tipo_tarefa"]]
    return secoes


def fila_hoje(
    propostas: list[sqlite3.Row],
    filtros: dict[str, str],
    motivos_atencao: dict[int, list[str]],
    excluir_proposta_id: int | None = None,
) -> list[sqlite3.Row]:
    prioridades = [filtros["tipo_tarefa"]] if filtros["tipo_tarefa"] in TAREFAS_HOJE_PRIORIDADE else list(TAREFAS_HOJE_PRIORIDADE)
    fila = []
    vistos: set[int] = set()
    for key in prioridades:
        for proposta in propostas:
            proposta_id = int(proposta["id"])
            if proposta_id == excluir_proposta_id or proposta_id in vistos:
                continue
            if classificar_bloco_operacao(proposta) != key:
                continue
            vistos.add(proposta_id)
            fila.append(proposta)
    return fila


def contexto_hoje(filtros: dict[str, str], excluir_proposta_id: int | None = None) -> dict[str, Any]:
    propostas_base = carregar_propostas_operacao()
    bancos = sorted({
        proposta.get("banco_operacao") or "-"
        for proposta in propostas_base
        if proposta.get("banco_operacao") and proposta.get("banco_operacao") != "-"
    })
    propostas = aplicar_filtros_hoje(propostas_base, filtros)
    secoes_todas = secoes_hoje(propostas, {"tipo_tarefa": "", "etapa": "", "banco": "", "verificacao": ""}, {})
    secoes = secoes_hoje(propostas, filtros, {})
    fila = fila_hoje(propostas, filtros, {}, excluir_proposta_id)
    primeira_proposta = fila[0] if fila else None
    interacoes_hoje = sum(1 for proposta in fila if interacao_hoje(proposta))

    contadores = {
        "paradas": len(next((secao["propostas"] for secao in secoes_todas if secao["key"] == "paradas"), [])),
        "cip": len(next((secao["propostas"] for secao in secoes_todas if secao["key"] == "cip"), [])),
        "averbacao": len(next((secao["propostas"] for secao in secoes_todas if secao["key"] == "averbacao"), [])),
        "pagamento": len(next((secao["propostas"] for secao in secoes_todas if secao["key"] == "pagamento"), [])),
        "total": len(fila),
        "interacoes_hoje": interacoes_hoje,
        "pendentes": max(0, len(fila) - interacoes_hoje),
    }
    return {
        "secoes": secoes,
        "secoes_todas": secoes_todas,
        "contadores": contadores,
        "filtros": filtros,
        "bancos": bancos,
        "status_opcoes": status_ativos(),
        "motivos_atencao": {},
        "primeira_proposta": primeira_proposta,
        "fila": fila,
    }


def proxima_tarefa_hoje(origem: Any, excluir_proposta_id: int | None = None) -> sqlite3.Row | None:
    filtros = filtros_hoje_de_url(origem)
    contexto = contexto_hoje(filtros, excluir_proposta_id)
    return contexto["primeira_proposta"]


@app.route("/hoje")
def hoje():
    contexto = contexto_hoje(filtros_hoje_de_args(request.args))

    return render_template(
        "hoje.html",
        **contexto,
        titulo="Hoje",
        subtitulo="Propostas que precisam de atenção agora.",
    )


@app.route("/agenda")
def agenda():
    visao = "semana" if limpar_texto(request.args.get("visao")) == "semana" else "mes"
    if visao == "semana":
        contexto = contexto_semana_agenda(data_agenda_de_args(request.args))
    else:
        contexto = contexto_calendario(mes_agenda_de_args(request.args))
    return render_template(
        "agenda.html",
        **contexto,
        visao_agenda=visao,
        titulo="Agenda",
        subtitulo="Compromissos, tarefas e retornos das propostas em um só calendário.",
    )


@app.route("/encerradas")
def encerradas():
    mes = limpar_texto(request.args.get("mes")) or mes_atual()
    funil_selecionado = funil_atual()
    filtro_funil, parametros_funil = filtro_sql_funil(funil_selecionado)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    filtro_mes_encerradas, parametros_mes_encerradas = filtro_encerradas_mes(mes)
    propostas = get_db().execute(
        f"""
        SELECT * FROM propostas
        WHERE status IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND {filtro_mes_encerradas}
          AND {filtro_funil} AND {filtro_vendedora}
        ORDER BY COALESCE(data_encerramento, data_atualizacao) DESC, id DESC
        """,
        (*parametros_mes_encerradas, *parametros_funil, *parametros_vendedora),
    ).fetchall()
    todas_propostas = buscar_todas_propostas_da_vendedora()
    propostas_encerradas = []
    for proposta in propostas:
        dados = dict(proposta)
        comissao_refin_vinculado = sum(
            float(refin["comissao"] or 0)
            for refin in refins_ativos_vinculados(proposta, todas_propostas)
        )
        dados["comissao_refin_vinculado"] = comissao_refin_vinculado
        dados["comissao_encerradas"] = float(proposta["comissao"] or 0) + comissao_refin_vinculado
        propostas_encerradas.append(dados)

    grupos = {
        "Pago - falta cair na promotora": [],
        "Pago - disponível para saque": [],
        "Pago - já sacado": [],
        "Perdido / Cancelado": [],
    }
    for proposta in propostas_encerradas:
        if proposta["status"] == "Pago":
            caiu = (proposta["valor_caiu_promotora"] or "NÃO")
            sacado = (proposta["valor_sacado"] or "NÃO")
            if sacado == "SIM":
                grupos["Pago - já sacado"].append(proposta)
            elif caiu == "SIM":
                grupos["Pago - disponível para saque"].append(proposta)
            else:
                grupos["Pago - falta cair na promotora"].append(proposta)
        else:
            grupos["Perdido / Cancelado"].append(proposta)
    totais_status = {
        status: {
            "qtd": len(itens),
            "comissao": sum(float(item["comissao_encerradas"] or 0) for item in itens),
        }
        for status, itens in grupos.items()
    }
    titulo_encerradas = (
        "Propostas encerradas"
        if funil_selecionado == FUNIL_PADRAO
        else f"Encerradas · {FUNIS[FUNIL_MARGEM]['nome']}"
    )
    subtitulo_encerradas = (
        "Pagas ficam separadas por comissão: falta cair, disponível para saque e já sacada."
        if funil_selecionado == FUNIL_PADRAO
        else f"Encerradas do {FUNIS[FUNIL_MARGEM]['nome']}. Pagas ficam separadas por comissão: falta cair, disponível para saque e já sacada."
    )
    return render_template(
        "encerradas.html",
        por_status=grupos,
        totais_status=totais_status,
        status_opcoes=nomes_status(funil_selecionado),
        titulo=titulo_encerradas,
        subtitulo=subtitulo_encerradas,
        modulo="encerradas",
        mes=mes,
        funil=funil_selecionado,
        funil_info=FUNIS[funil_selecionado],
    )


@app.route("/vendedor")
def vendedor():
    # Mantido para links antigos/favoritos. Agora há um único funil compartilhado.
    return redirect(url_for("funil"))


@app.route("/administrativo")
def administrativo():
    # Mantido para links antigos/favoritos. Agora há um único funil compartilhado.
    return redirect(url_for("funil"))


@app.route("/configuracoes", methods=["GET", "POST"])
def configuracoes():
    if request.method == "POST":
        acao = limpar_texto(request.form.get("acao")) or "agenda"
        if acao == "adicionar_vendedora":
            nome = limpar_texto(request.form.get("nome"))[:80]
            if not nome or nome.casefold() == "todas":
                flash("Informe um nome válido para a vendedora.", "erro")
                return redirect(url_for("configuracoes"))
            try:
                ordem = get_db().execute("SELECT COALESCE(MAX(ordem), 0) + 1 AS proxima FROM vendedoras").fetchone()["proxima"]
                get_db().execute(
                    "INSERT INTO vendedoras (nome, ativo, ordem, criado_em) VALUES (?, 1, ?, ?)",
                    (nome, ordem, agora_iso()),
                )
                get_db().commit()
                flash(f"Vendedora {nome} adicionada.", "ok")
            except sqlite3.IntegrityError:
                flash("Já existe uma vendedora com esse nome.", "erro")
            return redirect(url_for("configuracoes"))
        if acao == "alternar_vendedora":
            vendedora_id = request.form.get("vendedora_id", type=int)
            vendedora = get_db().execute("SELECT * FROM vendedoras WHERE id = ?", (vendedora_id,)).fetchone()
            if not vendedora:
                flash("Vendedora não encontrada.", "erro")
                return redirect(url_for("configuracoes"))
            novo_ativo = 0 if vendedora["ativo"] else 1
            if not novo_ativo and len(listar_vendedoras(apenas_ativas=True)) <= 1:
                flash("Mantenha pelo menos uma vendedora ativa.", "erro")
                return redirect(url_for("configuracoes"))
            get_db().execute("UPDATE vendedoras SET ativo = ? WHERE id = ?", (novo_ativo, vendedora_id))
            get_db().commit()
            flash(f"Vendedora {vendedora['nome']} {'ativada' if novo_ativo else 'desativada'}.", "ok")
            return redirect(url_for("configuracoes"))
        if acao == "renomear_vendedora":
            vendedora_id = request.form.get("vendedora_id", type=int)
            nome = limpar_texto(request.form.get("nome"))[:80]
            vendedora = get_db().execute("SELECT * FROM vendedoras WHERE id = ?", (vendedora_id,)).fetchone()
            if not vendedora or not nome or nome.casefold() == "todas":
                flash("Informe um nome válido para a vendedora.", "erro")
                return redirect(url_for("configuracoes"))
            try:
                get_db().execute("UPDATE vendedoras SET nome = ? WHERE id = ?", (nome, vendedora_id))
                get_db().execute("UPDATE propostas SET responsavel = ? WHERE responsavel = ?", (nome, vendedora["nome"]))
                chave_antiga = f"saldo_em_conta:{vendedora['nome']}"
                chave_nova = f"saldo_em_conta:{nome}"
                if chave_antiga != chave_nova:
                    ja_existe = get_db().execute(
                        "SELECT 1 FROM configuracoes WHERE chave = ?", (chave_nova,)
                    ).fetchone()
                    if not ja_existe:
                        get_db().execute(
                            "UPDATE configuracoes SET chave = ? WHERE chave = ?",
                            (chave_nova, chave_antiga),
                        )
                if limpar_texto(session.get("vendedora_atual")).casefold() == vendedora["nome"].casefold():
                    session["vendedora_atual"] = nome
                get_db().commit()
                flash("Vendedora renomeada e vínculos atualizados.", "ok")
            except sqlite3.IntegrityError:
                flash("Já existe uma vendedora com esse nome.", "erro")
            return redirect(url_for("configuracoes"))
        if acao == "documentos":
            caminho, erro = validar_pasta_base_anexos(request.form.get("anexos_base_dir"))
            if erro:
                flash(erro, "erro")
                return redirect(url_for("configuracoes"))
            salvar_configuracao("anexos_base_dir", str(caminho))
            get_db().commit()
            flash("Pasta base dos documentos atualizada. Novos anexos serão salvos nesse local.", "ok")
            return redirect(url_for("configuracoes"))
        if acao == "restaurar_documentos":
            get_db().execute("DELETE FROM configuracoes WHERE chave = 'anexos_base_dir'")
            get_db().commit()
            flash("Pasta base restaurada para o padrão da instalação.", "ok")
            return redirect(url_for("configuracoes"))

        try:
            antecedencia = int(request.form.get("agenda_antecedencia_minutos") or 0)
        except (TypeError, ValueError):
            antecedencia = 0
        if antecedencia not in AGENDA_ANTECEDENCIAS_MINUTOS:
            flash("Escolha uma antecedência válida para os avisos da agenda.", "erro")
            return redirect(url_for("configuracoes"))

        salvar_configuracao("agenda_antecedencia_minutos", antecedencia)
        salvar_configuracao("agenda_notificar_padrao", 1 if request.form.get("agenda_notificar_padrao") == "1" else 0)
        get_db().commit()
        flash("Configurações salvas.", "ok")
        return redirect(url_for("configuracoes"))

    return render_template(
        "configuracoes.html",
        antecedencias=AGENDA_ANTECEDENCIAS_MINUTOS,
        antecedencia_atual=agenda_antecedencia_minutos(),
        notificar_padrao=agenda_notificar_padrao(),
        pasta_anexos_atual=str(pasta_base_anexos()),
        pasta_anexos_padrao=str(ANEXOS_BASE_DIR_PADRAO),
        pasta_anexos_personalizada=bool(obter_configuracao("anexos_base_dir", "")),
        vendedoras_admin=listar_vendedoras(),
        titulo="Configurações",
        subtitulo="Personalize os alertas, o funil e a aparência do CRM.",
    )


def normalizar_formula_dashboard(configuracao: dict[str, Any], tipo_resultado: str = "numero") -> dict[str, Any]:
    primeiro = limpar_texto(configuracao.get("primeiro") or configuracao.get("indicador_a"))
    operacoes_brutas = configuracao.get("operacoes")
    if not isinstance(operacoes_brutas, list):
        operador_antigo = limpar_texto(configuracao.get("operador"))
        if tipo_resultado == "percentual" and operador_antigo == "dividir":
            operador_antigo = "percentual_de"
        operacoes_brutas = [{
            "operador": operador_antigo,
            "operando_tipo": "indicador",
            "indicador": limpar_texto(configuracao.get("indicador_b")),
        }] if operador_antigo else []

    operacoes: list[dict[str, Any]] = []
    for operacao in operacoes_brutas[:10]:
        if not isinstance(operacao, dict):
            continue
        operando_tipo = limpar_texto(operacao.get("operando_tipo")) or "indicador"
        try:
            valor = float(operacao.get("valor") or 0)
        except (TypeError, ValueError):
            valor = 0.0
        valor_exibicao = valor * 100 if operando_tipo == "percentual_fixo" else valor
        texto_valor = f"{valor_exibicao:.6f}".rstrip("0").rstrip(".").replace(".", ",")
        operacoes.append({
            "operador": limpar_texto(operacao.get("operador")),
            "operando_tipo": operando_tipo,
            "indicador": limpar_texto(operacao.get("indicador")),
            "valor": valor,
            "valor_exibicao": texto_valor or "0",
        })
    return {"primeiro": primeiro, "operacoes": operacoes, "limitar_zero": bool(configuracao.get("limitar_zero"))}


def carregar_dashboard_campos(apenas_ativos: bool = False) -> list[dict[str, Any]]:
    where = "WHERE ativo = 1" if apenas_ativos else ""
    rows = get_db().execute(
        f"SELECT * FROM dashboard_campos {where} ORDER BY ordem, id"
    ).fetchall()
    campos: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            configuracao = json.loads(item["configuracao_json"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            configuracao = {}
        item["configuracao"] = configuracao if isinstance(configuracao, dict) else {}
        if item["modalidade"] == "agregado":
            valores = item["configuracao"].get("filtro_valores")
            if not isinstance(valores, list):
                valor_antigo = limpar_texto(item["configuracao"].get("filtro_valor"))
                valores = [valor_antigo] if valor_antigo else []
            item["configuracao"]["filtro_valores"] = [
                limpar_texto(valor) for valor in valores if limpar_texto(valor)
            ]
        if item["modalidade"] == "formula":
            item["formula"] = normalizar_formula_dashboard(item["configuracao"], item["tipo"])
        campos.append(item)
    return campos


def carregar_dashboard_componentes(apenas_ativos: bool = False) -> list[dict[str, Any]]:
    where = "WHERE ativo = 1" if apenas_ativos else ""
    rows = get_db().execute(
        f"SELECT * FROM dashboard_componentes {where} ORDER BY ordem, chave"
    ).fetchall()
    componentes: list[dict[str, Any]] = []
    for row in rows:
        padrao = DASHBOARD_COMPONENTES_PADRAO.get(row["chave"])
        if not padrao:
            continue
        item = dict(padrao)
        item.update(dict(row))
        componentes.append(item)
    return componentes


def indicadores_dashboard_disponiveis(excluir_id: int | None = None) -> list[dict[str, str]]:
    nomes_componentes = {
        componente["chave"]: componente["nome"]
        for componente in carregar_dashboard_componentes()
    }
    indicadores = [
        {"chave": chave, "nome": nomes_componentes.get(chave, info["nome"]), "tipo": info["tipo"]}
        for chave, info in DASHBOARD_INDICADORES_BASE.items()
    ]
    for campo in carregar_dashboard_campos():
        if excluir_id and campo["id"] == excluir_id:
            continue
        indicadores.append({
            "chave": f"personalizado:{campo['id']}",
            "nome": campo["nome"],
            "tipo": campo["tipo"],
        })
    return indicadores


def dashboard_filtros_valores() -> dict[str, list[str]]:
    valores: dict[str, list[str]] = {"": []}
    for campo in DASHBOARD_FILTRO_CAMPOS:
        if not campo:
            continue
        rows = get_db().execute(
            f"""SELECT DISTINCT TRIM(COALESCE({campo}, '')) AS valor
                FROM propostas
                WHERE TRIM(COALESCE({campo}, '')) <> ''
                ORDER BY valor COLLATE NOCASE"""
        ).fetchall()
        valores[campo] = [row["valor"] for row in rows]
    return valores


def dados_campo_dashboard_form(campo_id: int | None = None) -> tuple[dict[str, Any], list[str]]:
    erros: list[str] = []
    nome = limpar_texto(request.form.get("nome"))
    tipo = limpar_texto(request.form.get("tipo"))
    modalidade = limpar_texto(request.form.get("modalidade"))
    cor = limpar_texto(request.form.get("cor"))
    try:
        ordem = max(1, int(request.form.get("ordem") or 1))
    except (TypeError, ValueError):
        ordem = 1
    ativo = 1 if request.form.get("ativo") == "1" else 0

    if not nome:
        erros.append("Informe o nome do campo do Dashboard.")
    if tipo not in DASHBOARD_CAMPO_TIPOS:
        erros.append("Escolha um tipo de valor válido.")
    if modalidade not in DASHBOARD_CAMPO_MODALIDADES:
        erros.append("Escolha uma origem válida para o indicador.")
    if cor not in DASHBOARD_CAMPO_CORES:
        cor = "azul"

    configuracao: dict[str, Any] = {}
    if modalidade == "agregado":
        operacao = limpar_texto(request.form.get("agregacao"))
        campo_valor = limpar_texto(request.form.get("campo_valor"))
        base_data = limpar_texto(request.form.get("base_data"))
        filtro_campo = limpar_texto(request.form.get("filtro_campo"))
        filtro_valores: list[str] = []
        for valor in request.form.getlist("filtro_valores"):
            valor_limpo = limpar_texto(valor)
            if valor_limpo and valor_limpo not in filtro_valores:
                filtro_valores.append(valor_limpo)
        valor_legado = limpar_texto(request.form.get("filtro_valor"))
        if valor_legado and valor_legado not in filtro_valores:
            filtro_valores.append(valor_legado)
        if operacao not in DASHBOARD_AGREGACOES:
            erros.append("Escolha como os dados das propostas serão calculados.")
        if operacao != "contagem" and campo_valor not in DASHBOARD_AGREGACAO_CAMPOS:
            erros.append("Escolha qual valor das propostas será usado no cálculo.")
        if base_data not in ("criacao", "encerramento"):
            erros.append("Escolha a referência mensal do indicador.")
        if filtro_campo not in DASHBOARD_FILTRO_CAMPOS:
            erros.append("Escolha um filtro de propostas válido.")
        if filtro_campo and not filtro_valores:
            erros.append("Escolha pelo menos um valor para o filtro de propostas.")
        configuracao = {
            "agregacao": operacao,
            "campo_valor": campo_valor if operacao != "contagem" else "id",
            "base_data": base_data,
            "filtro_campo": filtro_campo,
            "filtro_valores": filtro_valores if filtro_campo else [],
            "filtro_valor": filtro_valores[0] if filtro_campo and filtro_valores else "",
        }
    elif modalidade == "formula":
        indicador_a = limpar_texto(request.form.get("indicador_a"))
        chaves_validas = {item["chave"] for item in indicadores_dashboard_disponiveis(campo_id)}
        if indicador_a not in chaves_validas:
            erros.append("Escolha um indicador inicial válido para a fórmula.")
        operadores = request.form.getlist("operador")[:10]
        tipos_operandos = request.form.getlist("operando_tipo")[:10]
        indicadores_b = request.form.getlist("indicador_b")[:10]
        valores_fixos = request.form.getlist("valor_fixo")[:10]
        if not operadores:
            erros.append("Adicione pelo menos uma operação à fórmula.")
        operacoes = []
        for indice, operador in enumerate(operadores):
            operador = limpar_texto(operador)
            operando_tipo = limpar_texto(tipos_operandos[indice] if indice < len(tipos_operandos) else "indicador")
            indicador_b = limpar_texto(indicadores_b[indice] if indice < len(indicadores_b) else "")
            valor_texto = limpar_texto(valores_fixos[indice] if indice < len(valores_fixos) else "")
            if operador not in DASHBOARD_FORMULA_OPERACOES:
                erros.append(f"A operação {indice + 1} não é válida.")
            if operando_tipo not in DASHBOARD_FORMULA_OPERANDO_TIPOS:
                erros.append(f"Escolha a origem do valor na operação {indice + 1}.")
                operando_tipo = "indicador"
            valor = 0.0
            if operando_tipo == "indicador":
                if indicador_b not in chaves_validas:
                    erros.append(f"Escolha um indicador válido na operação {indice + 1}.")
            else:
                if not valor_texto:
                    erros.append(f"Informe o valor fixo da operação {indice + 1}.")
                valor = parse_percentual(valor_texto) if operando_tipo == "percentual_fixo" else parse_moeda(valor_texto)
                if operando_tipo == "percentual_fixo":
                    valor /= 100
            operacoes.append({
                "operador": operador,
                "operando_tipo": operando_tipo,
                "indicador": indicador_b if operando_tipo == "indicador" else "",
                "valor": valor,
            })
        configuracao = {
            "primeiro": indicador_a,
            "operacoes": operacoes,
            "limitar_zero": request.form.get("limitar_zero") == "1",
        }

    return {
        "nome": nome,
        "tipo": tipo,
        "modalidade": modalidade,
        "configuracao_json": json.dumps(configuracao, ensure_ascii=False),
        "configuracao": configuracao,
        "cor": cor,
        "ordem": ordem,
        "ativo": ativo,
    }, erros


def referencias_formula_dashboard(configuracao: dict[str, Any], tipo_resultado: str = "numero") -> list[str]:
    formula = normalizar_formula_dashboard(configuracao, tipo_resultado)
    referencias = [formula["primeiro"]] if formula["primeiro"] else []
    referencias.extend(
        operacao["indicador"]
        for operacao in formula["operacoes"]
        if operacao["operando_tipo"] == "indicador" and operacao["indicador"]
    )
    return referencias


def formula_dashboard_tem_ciclo(campo_id: int, configuracao_nova: dict[str, Any]) -> bool:
    if not campo_id:
        return False
    grafo: dict[int, list[int]] = {}
    for campo in carregar_dashboard_campos():
        config = configuracao_nova if campo["id"] == campo_id else campo["configuracao"]
        if (campo["id"] == campo_id or campo["modalidade"] == "formula") and config:
            dependencias = []
            for chave in referencias_formula_dashboard(config, campo["tipo"]):
                if limpar_texto(chave).startswith("personalizado:"):
                    try:
                        dependencias.append(int(str(chave).split(":", 1)[1]))
                    except (TypeError, ValueError):
                        pass
            grafo[campo["id"]] = dependencias

    visitando: set[int] = set()
    visitados: set[int] = set()

    def visitar(no: int) -> bool:
        if no in visitando:
            return True
        if no in visitados:
            return False
        visitando.add(no)
        if any(visitar(dependencia) for dependencia in grafo.get(no, [])):
            return True
        visitando.remove(no)
        visitados.add(no)
        return False

    return any(visitar(no) for no in grafo)


@app.route("/configuracoes/dashboard", methods=["GET", "POST"])
def configurar_dashboard():
    db = get_db()
    editar_id = int(request.values.get("editar") or 0) if str(request.values.get("editar") or "").isdigit() else 0
    campo_edicao = next((campo for campo in carregar_dashboard_campos() if campo["id"] == editar_id), None)

    if request.method == "POST":
        acao = limpar_texto(request.form.get("acao"))
        componente_chave = limpar_texto(request.form.get("componente_chave"))
        if acao in ("salvar_padrao", "ocultar_padrao", "restaurar_padrao"):
            if componente_chave not in DASHBOARD_COMPONENTES_PADRAO:
                flash("O item padrão do Dashboard não foi encontrado.", "erro")
                return redirect(url_for("configurar_dashboard"))
            if acao == "salvar_padrao":
                nome = limpar_texto(request.form.get("nome"))
                cor = limpar_texto(request.form.get("cor"))
                try:
                    ordem = max(1, int(request.form.get("ordem") or 1))
                except (TypeError, ValueError):
                    ordem = 1
                if not nome:
                    flash("Informe o nome do item do Dashboard.", "erro")
                    return redirect(url_for("configurar_dashboard", editar_padrao=componente_chave))
                if cor not in DASHBOARD_CAMPO_CORES:
                    cor = DASHBOARD_COMPONENTES_PADRAO[componente_chave]["cor"]
                db.execute(
                    """UPDATE dashboard_componentes
                       SET nome = ?, cor = ?, ordem = ?, ativo = 1, atualizado_em = ?
                       WHERE chave = ?""",
                    (nome, cor, ordem, agora_iso(), componente_chave),
                )
                flash("Item padrão do Dashboard atualizado.", "ok")
            else:
                ativo = 0 if acao == "ocultar_padrao" else 1
                db.execute(
                    "UPDATE dashboard_componentes SET ativo = ?, atualizado_em = ? WHERE chave = ?",
                    (ativo, agora_iso(), componente_chave),
                )
                flash("Item removido do Dashboard." if not ativo else "Item restaurado no Dashboard.", "ok")
            db.commit()
            mes = limpar_texto(request.form.get("mes"))
            if request.form.get("retorno") == "dashboard":
                return redirect(url_for(
                    "dashboard",
                    mes=mes or mes_atual(),
                    somente_mes="1" if request.form.get("somente_mes") == "1" else None,
                ))
            return redirect(url_for("configurar_dashboard"))

        campo_id = int(request.form.get("campo_id") or 0) if str(request.form.get("campo_id") or "").isdigit() else 0
        campo_existente = db.execute("SELECT * FROM dashboard_campos WHERE id = ?", (campo_id,)).fetchone() if campo_id else None

        if acao in ("criar", "salvar"):
            if acao == "salvar" and not campo_existente:
                flash("O campo do Dashboard não foi encontrado.", "erro")
                return redirect(url_for("configurar_dashboard"))
            dados, erros = dados_campo_dashboard_form(campo_id or None)
            if dados["modalidade"] == "formula" and formula_dashboard_tem_ciclo(campo_id, dados["configuracao"]):
                erros.append("Essa fórmula criaria uma dependência circular entre os campos.")
            if erros:
                for erro in erros:
                    flash(erro, "erro")
                destino = url_for("configurar_dashboard", editar=campo_id) if campo_id else url_for("configurar_dashboard")
                return redirect(destino)
            agora = agora_iso()
            if acao == "criar":
                db.execute(
                    """INSERT INTO dashboard_campos
                       (nome, tipo, modalidade, configuracao_json, cor, ordem, ativo, criado_em, atualizado_em)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (dados["nome"], dados["tipo"], dados["modalidade"], dados["configuracao_json"],
                     dados["cor"], dados["ordem"], dados["ativo"], agora, agora),
                )
                mensagem = "Campo adicionado ao Dashboard."
            else:
                db.execute(
                    """UPDATE dashboard_campos
                       SET nome = ?, tipo = ?, modalidade = ?, configuracao_json = ?, cor = ?,
                           ordem = ?, ativo = ?, atualizado_em = ?
                       WHERE id = ?""",
                    (dados["nome"], dados["tipo"], dados["modalidade"], dados["configuracao_json"],
                     dados["cor"], dados["ordem"], dados["ativo"], agora, campo_id),
                )
                mensagem = "Campo do Dashboard atualizado."
            db.commit()
            flash(mensagem, "ok")
            return redirect(url_for("configurar_dashboard"))

        if acao == "excluir":
            if not campo_existente:
                flash("O campo do Dashboard não foi encontrado.", "erro")
                return redirect(url_for("configurar_dashboard"))
            chave = f"personalizado:{campo_id}"
            dependentes = []
            for campo in carregar_dashboard_campos():
                config = campo["configuracao"]
                if campo["modalidade"] == "formula" and chave in referencias_formula_dashboard(config, campo["tipo"]):
                    dependentes.append(campo["nome"])
            if dependentes:
                flash(f"Este campo é usado por: {', '.join(dependentes)}. Edite essas fórmulas antes de excluir.", "erro")
                return redirect(url_for("configurar_dashboard"))
            db.execute("DELETE FROM dashboard_campos WHERE id = ?", (campo_id,))
            db.commit()
            flash("Campo removido do Dashboard.", "ok")
            if request.form.get("retorno") == "dashboard":
                return redirect(url_for(
                    "dashboard",
                    mes=limpar_texto(request.form.get("mes")) or mes_atual(),
                    somente_mes="1" if request.form.get("somente_mes") == "1" else None,
                ))
            return redirect(url_for("configurar_dashboard"))

    if campo_edicao:
        formulario = dict(campo_edicao)
    else:
        proxima_ordem = get_db().execute("SELECT COALESCE(MAX(ordem), 0) + 1 AS ordem FROM dashboard_campos").fetchone()["ordem"]
        formulario = {
            "id": 0, "nome": "", "tipo": "moeda", "modalidade": "manual",
            "configuracao": {},
            "formula": {
                "primeiro": "total",
                "operacoes": [{
                    "operador": "somar", "operando_tipo": "indicador",
                    "indicador": "pagas", "valor": 0, "valor_exibicao": "0",
                }],
                "limitar_zero": False,
            },
            "cor": "azul", "ordem": proxima_ordem, "ativo": 1,
        }
    formulario.setdefault("formula", {
        "primeiro": "total",
        "operacoes": [{
            "operador": "somar", "operando_tipo": "indicador",
            "indicador": "pagas", "valor": 0, "valor_exibicao": "0",
        }],
        "limitar_zero": False,
    })
    return render_template(
        "dashboard_config.html",
        campos=carregar_dashboard_campos(),
        componentes=carregar_dashboard_componentes(),
        editar_padrao=limpar_texto(request.args.get("editar_padrao")),
        campo=formulario,
        indicadores=indicadores_dashboard_disponiveis(formulario.get("id") or None),
        filtros_valores=dashboard_filtros_valores(),
        tipos=DASHBOARD_CAMPO_TIPOS,
        modalidades=DASHBOARD_CAMPO_MODALIDADES,
        cores=DASHBOARD_CAMPO_CORES,
        agregacoes=DASHBOARD_AGREGACOES,
        campos_agregacao=DASHBOARD_AGREGACAO_CAMPOS,
        campos_filtro=DASHBOARD_FILTRO_CAMPOS,
        formula_operacoes=DASHBOARD_FORMULA_OPERACOES,
        formula_operando_tipos=DASHBOARD_FORMULA_OPERANDO_TIPOS,
        titulo="Campos do Dashboard",
        subtitulo="Crie indicadores manuais, cálculos sobre propostas e fórmulas personalizadas.",
    )



@app.route("/configuracoes/status", methods=["GET", "POST"])
def configurar_status():
    db = get_db()
    funil = funil_atual()
    voltar = lambda: redirect(url_for("configurar_status", funil=funil))  # noqa: E731
    if request.method == "POST":
        acao = limpar_texto(request.form.get("acao"))

        if acao == "adicionar":
            nome = limpar_texto(request.form.get("nome"))
            grupo = "geral"
            if not nome:
                flash("Informe o nome da etapa.", "erro")
                return voltar()
            existe = db.execute(
                "SELECT id FROM status_etapas WHERE nome = ? AND funil = ?", (nome, funil)
            ).fetchone()
            if existe:
                flash("Já existe uma etapa com esse nome.", "erro")
                return voltar()
            proxima_ordem = db.execute(
                "SELECT COALESCE(MAX(ordem), 0) + 1 AS ordem FROM status_etapas WHERE funil = ?",
                (funil,),
            ).fetchone()["ordem"]
            db.execute(
                "INSERT INTO status_etapas (nome, funil, grupo, ordem, ativo) VALUES (?, ?, ?, ?, 1)",
                (nome, funil, grupo, proxima_ordem),
            )
            db.commit()
            flash("Etapa adicionada.", "ok")
            return voltar()

        if acao == "salvar":
            # Compatibilidade com versões antigas da tela de etapas.
            etapa_id = int(request.form.get("etapa_id") or 0)
            etapa = db.execute("SELECT * FROM status_etapas WHERE id = ?", (etapa_id,)).fetchone()
            if not etapa:
                flash("Etapa não encontrada.", "erro")
                return voltar()
            funil_etapa = normalizar_funil(etapa["funil"])
            nome = limpar_texto(request.form.get("nome"))
            grupo = "geral"
            ordem = int(request.form.get("ordem") or etapa["ordem"] or 0)
            ativo = 1 if request.form.get("ativo") == "1" else 0
            if not nome:
                flash("O nome da etapa não pode ficar vazio.", "erro")
                return voltar()
            duplicada = db.execute(
                "SELECT id FROM status_etapas WHERE nome = ? AND funil = ? AND id <> ?",
                (nome, funil_etapa, etapa_id),
            ).fetchone()
            if duplicada:
                flash("Já existe outra etapa com esse nome.", "erro")
                return voltar()
            db.execute(
                "UPDATE status_etapas SET nome = ?, grupo = ?, ordem = ?, ativo = ? WHERE id = ?",
                (nome, grupo, ordem, ativo, etapa_id),
            )
            if nome != etapa["nome"]:
                renomear_status_propostas(funil_etapa, etapa["nome"], nome)
            db.commit()
            flash("Etapa atualizada.", "ok")
            return voltar()

        if acao == "salvar_todas":
            ids = request.form.getlist("etapa_id")
            nomes = request.form.getlist("nome")
            ordens = request.form.getlist("ordem")
            ativos = request.form.getlist("ativo")

            if not ids:
                flash("Nenhuma etapa enviada para salvar.", "erro")
                return voltar()

            total = min(len(ids), len(nomes), len(ordens), len(ativos))
            dados = []
            nomes_normalizados = []

            for idx in range(total):
                try:
                    etapa_id = int(ids[idx])
                except (TypeError, ValueError):
                    continue
                nome = limpar_texto(nomes[idx])
                if not nome:
                    flash("Nenhuma etapa pode ficar sem nome.", "erro")
                    return voltar()
                nome_chave = nome.casefold()
                if nome_chave in nomes_normalizados:
                    flash(f"Existe etapa duplicada com o nome: {nome}.", "erro")
                    return voltar()
                nomes_normalizados.append(nome_chave)
                try:
                    ordem = int(ordens[idx] or idx + 1)
                except (TypeError, ValueError):
                    ordem = idx + 1
                ativo = 1 if str(ativos[idx]) == "1" else 0
                dados.append((etapa_id, nome, ordem, ativo))

            etapas_atuais = {
                row["id"]: row
                for row in db.execute(
                    "SELECT * FROM status_etapas WHERE funil = ?", (funil,)
                ).fetchall()
            }

            for etapa_id, nome, ordem, ativo in dados:
                etapa = etapas_atuais.get(etapa_id)
                if not etapa:
                    continue
                duplicada = db.execute(
                    "SELECT id FROM status_etapas WHERE nome = ? AND funil = ? AND id <> ?",
                    (nome, funil, etapa_id),
                ).fetchone()
                if duplicada:
                    flash(f"Já existe outra etapa com o nome: {nome}.", "erro")
                    return voltar()

            for etapa_id, nome, ordem, ativo in dados:
                etapa = etapas_atuais.get(etapa_id)
                if not etapa:
                    continue
                funil_etapa = normalizar_funil(etapa["funil"])
                db.execute(
                    "UPDATE status_etapas SET nome = ?, grupo = ?, ordem = ?, ativo = ? WHERE id = ?",
                    (nome, "geral", ordem, ativo, etapa_id),
                )
                if nome != etapa["nome"]:
                    renomear_status_propostas(funil_etapa, etapa["nome"], nome)

            db.commit()
            flash("Etapas atualizadas com sucesso.", "ok")
            return voltar()

        if acao == "excluir":
            etapa_id = int(request.form.get("etapa_id") or 0)
            destino = limpar_texto(request.form.get("destino_status"))
            etapa = db.execute("SELECT * FROM status_etapas WHERE id = ?", (etapa_id,)).fetchone()
            if not etapa:
                flash("Etapa não encontrada.", "erro")
                return voltar()
            funil_etapa = normalizar_funil(etapa["funil"])
            if not destino or destino == etapa["nome"] or not status_valido(destino, funil_etapa):
                flash("Escolha uma etapa de destino válida antes de excluir.", "erro")
                return voltar()
            filtro_funil, parametros_funil = filtro_sql_funil(funil_etapa)
            db.execute(
                f"UPDATE propostas SET status = ? WHERE status = ? AND {filtro_funil}",
                (destino, etapa["nome"], *parametros_funil),
            )
            db.execute("DELETE FROM status_etapas WHERE id = ?", (etapa_id,))
            db.commit()
            flash("Etapa excluída e propostas movidas para a etapa escolhida.", "ok")
            return voltar()

    etapas = carregar_status_etapas(funil)
    return render_template(
        "status_config.html",
        etapas=etapas,
        funil=funil,
        funil_info=FUNIS[funil],
        STATUS_LIST=nomes_status(funil),
        titulo="Configurar etapas",
        subtitulo="Edite os nomes, a ordem e quais etapas ficam ativas no funil.",
    )


def grupo_promotora_dashboard(valor: Any) -> str:
    """Agrupa as variações usadas no CRM nas duas promotoras comparadas."""
    promotora = remover_acentos(limpar_texto(valor)).upper()
    if promotora.startswith("UNICA"):
        return "Única"
    if promotora.startswith("VIEIRA"):
        return "Vieira"
    return ""


def comparativo_promotoras_dashboard(
    propostas_mes: list[sqlite3.Row],
    propostas_pagas_mes: list[sqlite3.Row | dict[str, Any]],
) -> dict[str, Any]:
    """Compara comissão paga e operações consideradas no mês de Única e Vieira.

    Comissão é somada por registro financeiro considerado pago. Na quantidade digitada,
    o refin que forma um par válido com sua Portabilidade com Refinanciamento
    é omitido, mantendo a operação como uma única proposta.
    """
    nomes = ("Única", "Vieira")
    comissoes = {nome: 0.0 for nome in nomes}
    quantidades = {nome: 0 for nome in nomes}

    for proposta in propostas_pagas_mes:
        grupo = grupo_promotora_dashboard(proposta["promotora"])
        if grupo:
            comissoes[grupo] += float(proposta["comissao"] or 0)

    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    todas_propostas = get_db().execute(
        f"""
        SELECT id, produto, promotora, portabilidade_id, numero_proposta,
               numero_port_vinculada, numero_refin_vinculada
        FROM propostas
        WHERE {filtro_vendedora}
        """,
        parametros_vendedora,
    ).fetchall()
    ports = [proposta for proposta in todas_propostas if produto_eh_portabilidade_com_refin(proposta)]
    refins_vinculados = {
        refin["id"]
        for refin in todas_propostas
        if proposta_eh_refin_vinculado(refin)
        and any(propostas_formam_par_port_refin(port, refin) for port in ports)
    }

    for proposta in propostas_mes:
        grupo = grupo_promotora_dashboard(proposta["promotora"])
        if grupo and proposta["id"] not in refins_vinculados:
            quantidades[grupo] += 1

    def montar_serie(valores: dict[str, float | int]) -> dict[str, Any]:
        total = sum(valores.values())
        return {
            "total": total,
            "itens": [
                {
                    "nome": nome,
                    "valor": valores[nome],
                    "percentual": round((valores[nome] / total * 100), 1) if total else 0,
                }
                for nome in nomes
            ],
        }

    return {
        "comissao": montar_serie(comissoes),
        "propostas": montar_serie(quantidades),
    }


def consulta_dashboard(mes: str, incluir_anteriores: bool = True) -> dict[str, Any]:
    db = get_db()
    filtro_mes_propostas, parametros_mes_propostas = filtro_propostas_mes_dashboard(
        mes,
        incluir_anteriores,
    )
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    filtro_funil, parametros_funil = filtro_sql_funil(FUNIL_PADRAO)
    filtro_vendedora = f"({filtro_vendedora}) AND {filtro_funil}"
    parametros_vendedora = [*parametros_vendedora, *parametros_funil]
    filtro_mes_encerradas, parametros_mes_encerradas = filtro_encerradas_mes(mes)
    propostas = db.execute(
        f"SELECT * FROM propostas WHERE {filtro_mes_propostas} AND {filtro_vendedora} ORDER BY data_criacao DESC",
        (*parametros_mes_propostas, *parametros_vendedora),
    ).fetchall()
    propostas_encerradas_mes = db.execute(
        f"""
        SELECT *
        FROM propostas
        WHERE status IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND {filtro_mes_encerradas}
          AND {filtro_vendedora}
        """,
        (*parametros_mes_encerradas, *parametros_vendedora),
    ).fetchall()
    todas_propostas = db.execute(
        f"SELECT * FROM propostas WHERE {filtro_vendedora}",
        parametros_vendedora,
    ).fetchall()
    placeholders_comissao_prevista = ", ".join("?" for _ in STATUS_COMISSAO_PREVISTA)
    filtro_criacao_comissao_prevista = ""
    parametros_comissao_prevista: list[Any] = [
        *STATUS_COMISSAO_PREVISTA,
        *parametros_vendedora,
    ]
    if not incluir_anteriores:
        filtro_criacao_comissao_prevista = "AND substr(data_criacao, 1, 7) = ?"
        parametros_comissao_prevista.append(mes)
    propostas_comissao_prevista = db.execute(
        f"""
        SELECT *
        FROM propostas
        WHERE status IN ({placeholders_comissao_prevista})
          AND {filtro_vendedora}
          {filtro_criacao_comissao_prevista}
        """,
        parametros_comissao_prevista,
    ).fetchall()
    propostas_operacoes = propostas_como_operacoes(propostas, todas_propostas)
    propostas_herdadas_registros = [
        proposta
        for proposta in propostas
        if limpar_texto(proposta["data_criacao"])[:7] < mes
    ]
    propostas_herdadas = propostas_como_operacoes(propostas_herdadas_registros, todas_propostas)
    pagas_registros = [p for p in propostas_encerradas_mes if p["status"] == "Pago"]
    perdidas_registros = [p for p in propostas_encerradas_mes if p["status"] in ("Perdido", "Cancelado", "Perdido / Cancelado")]
    pagas_anteriores = propostas_como_operacoes(
        [
            proposta
            for proposta in pagas_registros
            if limpar_texto(
                proposta["data_encerramento"]
                or proposta["data_atualizacao"]
                or proposta["data_criacao"]
            )[:7] < mes
        ],
        todas_propostas,
    )
    pagas = propostas_como_operacoes(pagas_registros, todas_propostas)
    perdidas = propostas_como_operacoes(perdidas_registros, todas_propostas)
    pagas_financeiras = registros_financeiros_pagos(pagas_registros, todas_propostas)
    pagas_mes = db.execute(
        f"""SELECT * FROM propostas WHERE status = 'Pago'
        AND substr(COALESCE(data_encerramento, data_atualizacao, data_criacao), 1, 7) = ?
        AND {filtro_vendedora}""",
        (mes, *parametros_vendedora),
    ).fetchall()
    comissao_paga_historica = sum(
        float(p["comissao"] or 0)
        for p in registros_financeiros_pagos(pagas_mes, todas_propostas)
    )
    bancos_origem_encerradas = agrupar_bancos_origem_encerradas(
        [proposta for proposta in pagas if produto_eh_portabilidade_com_refin(proposta)],
        [proposta for proposta in perdidas if produto_eh_portabilidade_com_refin(proposta)],
    )
    propostas_comissao_prevista = [
        proposta
        for proposta in propostas_comissao_prevista
        if not (
            proposta_eh_refin_vinculado(proposta)
            and any(
                proposta_esta_encerrada(port)
                and propostas_formam_par_port_refin(port, proposta)
                for port in todas_propostas
                if produto_eh_portabilidade_com_refin(port)
            )
        )
    ]
    total = len(propostas_operacoes)
    troco_previsto = sum(float(p["troco"] or 0) for p in propostas)
    troco_pago = db.execute(
        f"""
        SELECT COALESCE(SUM(troco), 0) AS total
        FROM propostas
        WHERE status = 'Pago'
          AND substr(COALESCE(data_encerramento, data_atualizacao, data_criacao), 1, 7) = ?
          AND {filtro_vendedora}
        """,
        (mes, *parametros_vendedora),
    ).fetchone()["total"]
    comissao_prevista = sum(float(p["comissao"] or 0) for p in propostas_comissao_prevista)
    comissao_paga = sum(float(p["comissao"] or 0) for p in pagas_financeiras)
    valor_a_sacar = sum(float(p["comissao"] or 0) for p in pagas_financeiras if (p["valor_caiu_promotora"] or "NÃO") == "SIM" and (p["valor_sacado"] or "NÃO") != "SIM")
    falta_cair_promotora = sum(float(p["comissao"] or 0) for p in pagas_financeiras if (p["valor_caiu_promotora"] or "NÃO") != "SIM")
    valor_ja_sacado = sum(float(p["comissao"] or 0) for p in pagas_financeiras if (p["valor_sacado"] or "NÃO") == "SIM")
    saldo_atual = saldo_em_conta() if mes >= mes_atual() else 0.0
    valor_a_receber = valor_a_sacar + falta_cair_promotora + saldo_atual
    valor_previsto = comissao_prevista + valor_a_receber
    comparativo_promotoras = comparativo_promotoras_dashboard(propostas, pagas_financeiras)

    def agrupar(campo: str) -> list[dict[str, Any]]:
        contagens: dict[str, int] = {}
        for proposta in propostas_operacoes:
            nome = limpar_texto(proposta[campo]) or "Não informado"
            contagens[nome] = contagens.get(nome, 0) + 1
        rows = sorted(contagens.items(), key=lambda item: (-item[1], item[0]))
        maior = max([qtd for _, qtd in rows], default=1)
        return [
            {"nome": nome, "qtd": qtd, "percentual": round((qtd / maior) * 100, 1)}
            for nome, qtd in rows
        ]

    return {
        "mes": mes,
        "incluir_anteriores": incluir_anteriores,
        "total": total,
        "propostas_herdadas": len(propostas_herdadas),
        "pagas_anteriores": len(pagas_anteriores),
        "pagas": len(pagas),
        "perdidas": len(perdidas),
        "troco_previsto": troco_previsto,
        "troco_pago": troco_pago,
        "comissao_prevista": comissao_prevista,
        "comissao_prevista_status": STATUS_COMISSAO_PREVISTA,
        "comissao_paga": comissao_paga,
        "comissao_paga_historica": comissao_paga_historica,
        "valor_a_sacar": valor_a_sacar,
        "falta_cair_promotora": falta_cair_promotora,
        "valor_ja_sacado": valor_ja_sacado,
        "saldo_em_conta": saldo_atual,
        "valor_a_receber": valor_a_receber if mes >= mes_atual() else 0.0,
        "valor_previsto": valor_previsto,
        "comparativo_promotoras": comparativo_promotoras,
        "por_status": agrupar("status"),
        "por_banco": agrupar("banco_digitado"),
        "por_produto": agrupar("produto"),
        "por_banco_origem_pagas": bancos_origem_encerradas["pagas"],
        "por_banco_origem_reprovadas": bancos_origem_encerradas["reprovadas"],
    }


def consulta_dashboard_margem(mes: str, incluir_anteriores: bool = True) -> dict[str, Any]:
    """Indicadores exclusivos do funil Margem de Aumento.

    Fica separado do dashboard principal para a operação sazonal não se
    misturar com as propostas comuns do mês.
    """
    db = get_db()
    filtro_mes, parametros_mes = filtro_propostas_mes_dashboard(mes, incluir_anteriores)
    filtro_funil, parametros_funil = filtro_sql_funil(FUNIL_MARGEM)
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    filtro_mes_encerradas, parametros_mes_encerradas = filtro_encerradas_mes(mes)
    propostas = db.execute(
        f"""
        SELECT * FROM propostas
        WHERE ({filtro_mes}) AND {filtro_funil} AND {filtro_vendedora}
        ORDER BY data_criacao DESC
        """,
        (*parametros_mes, *parametros_funil, *parametros_vendedora),
    ).fetchall()
    propostas_encerradas_mes = db.execute(
        f"""
        SELECT *
        FROM propostas
        WHERE status IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')
          AND {filtro_mes_encerradas}
          AND {filtro_funil} AND {filtro_vendedora}
        """,
        (*parametros_mes_encerradas, *parametros_funil, *parametros_vendedora),
    ).fetchall()
    todas_propostas = buscar_todas_propostas_da_vendedora()

    placeholders_comissao_prevista = ", ".join("?" for _ in STATUS_COMISSAO_PREVISTA)
    filtro_criacao_comissao_prevista = ""
    parametros_comissao_prevista: list[Any] = [
        *STATUS_COMISSAO_PREVISTA,
        *parametros_funil,
        *parametros_vendedora,
    ]
    if not incluir_anteriores:
        filtro_criacao_comissao_prevista = "AND substr(data_criacao, 1, 7) = ?"
        parametros_comissao_prevista.append(mes)
    propostas_comissao_prevista = db.execute(
        f"""
        SELECT *
        FROM propostas
        WHERE status IN ({placeholders_comissao_prevista})
          AND {filtro_funil} AND {filtro_vendedora}
          {filtro_criacao_comissao_prevista}
        """,
        parametros_comissao_prevista,
    ).fetchall()

    operacoes = propostas_como_operacoes(propostas, todas_propostas)
    pagas_registros = [p for p in propostas_encerradas_mes if p["status"] == "Pago"]
    perdidas_registros = [
        p for p in propostas_encerradas_mes if p["status"] in ("Perdido", "Cancelado", "Perdido / Cancelado")
    ]
    pagas = propostas_como_operacoes(pagas_registros, todas_propostas)
    perdidas = propostas_como_operacoes(perdidas_registros, todas_propostas)
    pagas_financeiras = registros_financeiros_pagos(pagas_registros, todas_propostas)

    comissao_prevista = sum(float(p["comissao"] or 0) for p in propostas_comissao_prevista)
    comissao_paga = sum(float(p["comissao"] or 0) for p in pagas_financeiras)
    valor_a_sacar = sum(
        float(p["comissao"] or 0)
        for p in pagas_financeiras
        if (p["valor_caiu_promotora"] or "NÃO") == "SIM" and (p["valor_sacado"] or "NÃO") != "SIM"
    )
    falta_cair_promotora = sum(
        float(p["comissao"] or 0)
        for p in pagas_financeiras
        if (p["valor_caiu_promotora"] or "NÃO") != "SIM"
    )
    valor_ja_sacado = sum(
        float(p["comissao"] or 0)
        for p in pagas_financeiras
        if (p["valor_sacado"] or "NÃO") == "SIM"
    )

    contagens: dict[str, int] = {}
    for proposta in operacoes:
        nome = limpar_texto(proposta["status"]) or "Não informado"
        contagens[nome] = contagens.get(nome, 0) + 1
    linhas = sorted(contagens.items(), key=lambda item: (-item[1], item[0]))
    maior = max([qtd for _, qtd in linhas], default=1)

    return {
        "mes": mes,
        "total": len(operacoes),
        "pagas": len(pagas),
        "perdidas": len(perdidas),
        "comissao_prevista": comissao_prevista,
        "comissao_paga": comissao_paga,
        "valor_a_sacar": valor_a_sacar,
        "falta_cair_promotora": falta_cair_promotora,
        "valor_ja_sacado": valor_ja_sacado,
        "por_status": [
            {"nome": nome, "qtd": qtd, "percentual": round((qtd / maior) * 100, 1)}
            for nome, qtd in linhas
        ],
    }


def saldo_em_conta() -> float:
    nome = vendedora_atual_nome()
    if nome is None:
        registro = get_db().execute(
            "SELECT valor FROM configuracoes WHERE chave = 'saldo_em_conta'"
        ).fetchone()
    else:
        registro = get_db().execute(
            "SELECT valor FROM configuracoes WHERE chave = ?",
            (f"saldo_em_conta:{nome}",),
        ).fetchone()
    return parse_moeda(registro["valor"]) if registro else 0.0


def calcular_agregado_dashboard(
    configuracao: dict[str, Any],
    mes: str,
    incluir_anteriores: bool = True,
) -> float:
    agregacao = configuracao.get("agregacao")
    campo_valor = configuracao.get("campo_valor")
    base_data = configuracao.get("base_data")
    filtro_campo = configuracao.get("filtro_campo") or ""
    valores_configurados = configuracao.get("filtro_valores")
    if isinstance(valores_configurados, list):
        filtro_valores = [limpar_texto(valor) for valor in valores_configurados if limpar_texto(valor)]
    else:
        filtro_valor_antigo = limpar_texto(configuracao.get("filtro_valor"))
        filtro_valores = [filtro_valor_antigo] if filtro_valor_antigo else []

    if agregacao == "contagem":
        expressao = "COUNT(*)"
    elif agregacao in ("soma", "media") and campo_valor in DASHBOARD_AGREGACAO_CAMPOS:
        funcao = "SUM" if agregacao == "soma" else "AVG"
        expressao = f"{funcao}(COALESCE({campo_valor}, 0))"
    else:
        return 0.0

    somar_comissao_por_status_como_operacao = (
        agregacao == "soma"
        and campo_valor == "comissao"
        and base_data != "encerramento"
        and filtro_campo == "status"
        and bool(filtro_valores)
    )

    if base_data == "encerramento":
        filtro_mes_encerradas, params = filtro_encerradas_mes(mes)
        where = [
            "status IN ('Pago', 'Perdido / Cancelado', 'Perdido', 'Cancelado')",
            filtro_mes_encerradas,
        ]
    else:
        filtro_mes_propostas, params = filtro_propostas_mes_dashboard(mes, incluir_anteriores)
        where = [filtro_mes_propostas]
    filtro_vendedora, parametros_vendedora = filtro_sql_vendedora()
    if parametros_vendedora:
        where.append(filtro_vendedora)
        params.extend(parametros_vendedora)
    filtro_funil, parametros_funil = filtro_sql_funil(FUNIL_PADRAO)
    where.append(filtro_funil)
    params.extend(parametros_funil)
    if (
        not somar_comissao_por_status_como_operacao
        and filtro_campo in DASHBOARD_FILTRO_CAMPOS
        and filtro_campo
        and filtro_valores
    ):
        placeholders = ", ".join("UPPER(?)" for _ in filtro_valores)
        where.append(f"UPPER(TRIM(COALESCE({filtro_campo}, ''))) IN ({placeholders})")
        params.extend(filtro_valores)

    if somar_comissao_por_status_como_operacao:
        propostas = get_db().execute(
            f"SELECT * FROM propostas WHERE {' AND '.join(where)}",
            params,
        ).fetchall()
        status_presentes = list(dict.fromkeys(
            limpar_texto(proposta["status"])
            for proposta in propostas
            if limpar_texto(proposta["status"])
        ))
        _, totais_status = agrupar_cards_funil(propostas, status_presentes)
        status_filtrados = {limpar_texto(status).casefold() for status in filtro_valores}
        return sum(
            float(total["comissao"] or 0)
            for status, total in totais_status.items()
            if limpar_texto(status).casefold() in status_filtrados
        )

    registro = get_db().execute(
        f"SELECT {expressao} AS valor FROM propostas WHERE {' AND '.join(where)}",
        params,
    ).fetchone()
    return float(registro["valor"] or 0)


def formatar_valor_dashboard(valor: float, tipo: str) -> str:
    if tipo == "moeda":
        return br_moeda(valor)
    if tipo == "percentual":
        return br_percentual(valor)
    if abs(valor - round(valor)) < 0.00001:
        return f"{int(round(valor)):,}".replace(",", ".")
    texto = f"{valor:,.2f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def ajuda_indicador_padrao_dashboard(chave: str, dados: dict[str, Any]) -> str:
    nota_pendencias = (
        " No mês atual, também inclui operações de meses anteriores que continuam ativas; "
        "a data de criação original não é alterada."
        if dados.get("mes") == mes_atual() and dados.get("incluir_anteriores", True)
        else ""
    )
    nota_comissoes_anteriores = (
        " No mês atual, inclui comissões pagas de meses anteriores que ainda não foram sacadas; "
        "elas são migradas para cá e voltam ao mês original apenas quando marcadas como sacadas."
        if dados.get("mes") == mes_atual()
        else ""
    )
    ajudas = {
        "total": "Conta as operações consideradas no mês selecionado. Port + Refin vinculados contam uma vez." + nota_pendencias,
        "pagas": "Conta as operações encerradas como Pago no mês selecionado. Port + Refin vinculados contam uma vez." + nota_comissoes_anteriores,
        "perdidas": "Conta as operações encerradas como Perdido ou Cancelado no mês selecionado. Port + Refin vinculados contam uma vez.",
        "troco_previsto": "Soma o Troco de todas as propostas consideradas no mês selecionado." + nota_pendencias,
        "troco_pago": "Soma o Troco das propostas encerradas como Pago no mês selecionado.",
        "comissao_prevista": (
            "Soma a Comissão atual de todas as propostas nos status: "
            f"{', '.join(dados['comissao_prevista_status'])}. "
            "Refins cuja Port vinculada já foi encerrada não entram neste previsto. "
            + (
                "Este indicador considera a carteira atual, sem limitar pelo mês selecionado."
                if dados.get("incluir_anteriores", True)
                else "Com o filtro ativo, considera apenas propostas criadas no mês selecionado."
            )
        ),
        "comissao_paga": "Soma as comissões das operações pagas no mês, incluindo Port + Refin vinculados." + nota_comissoes_anteriores,
        "valor_a_sacar": (
            "Soma as comissões das operações pagas no mês em que Valor caiu na promotora = SIM "
            "e Valor sacado é diferente de SIM." + nota_comissoes_anteriores
        ),
        "falta_cair_promotora": (
            "Soma as comissões das operações pagas no mês em que Valor caiu na promotora "
            "é diferente de SIM." + nota_comissoes_anteriores
        ),
        "valor_ja_sacado": (
            "Soma as comissões das operações pagas no mês em que Valor sacado = SIM."
        ),
        "saldo_em_conta": "Valor informado manualmente no botão de editar deste cartão.",
        "valor_a_receber": (
            "Valor a receber = Valor a sacar + Falta cair na promotora + Saldo em conta."
        ),
        "valor_previsto": (
            "Valor previsto = Comissão prevista + Valor a sacar + "
            "Falta cair na promotora + Saldo em conta."
        ),
    }
    return ajudas.get(chave, "")


def ajuda_indicador_personalizado_dashboard(
    campo: dict[str, Any],
    mes: str,
    nomes_indicadores: dict[str, str],
    incluir_anteriores: bool = True,
) -> str:
    mes_exibicao = f"{mes[5:7]}/{mes[:4]}" if len(mes) >= 7 else mes
    modalidade = campo.get("modalidade")
    configuracao = campo.get("configuracao") or {}

    if modalidade == "manual":
        return f"Valor informado manualmente para {mes_exibicao}; não há cálculo automático."

    if modalidade == "agregado":
        agregacao = configuracao.get("agregacao")
        campo_valor = configuracao.get("campo_valor")
        if agregacao == "contagem":
            descricao = "Conta as propostas"
        elif agregacao == "soma":
            descricao = f"Soma o campo {DASHBOARD_AGREGACAO_CAMPOS.get(campo_valor, campo_valor)} das propostas"
        else:
            descricao = f"Calcula a média do campo {DASHBOARD_AGREGACAO_CAMPOS.get(campo_valor, campo_valor)} das propostas"

        if configuracao.get("base_data") == "encerramento":
            descricao += f" encerradas em {mes_exibicao}"
        elif mes == mes_atual() and incluir_anteriores:
            descricao += (
                f" consideradas em {mes_exibicao}: criadas no mês ou trazidas de meses anteriores "
                "por ainda estarem ativas"
            )
        else:
            descricao += f" criadas em {mes_exibicao}"

        filtro_campo = limpar_texto(configuracao.get("filtro_campo"))
        filtro_valores = configuracao.get("filtro_valores")
        if not isinstance(filtro_valores, list):
            filtro_legado = limpar_texto(configuracao.get("filtro_valor"))
            filtro_valores = [filtro_legado] if filtro_legado else []
        filtro_valores = [limpar_texto(valor) for valor in filtro_valores if limpar_texto(valor)]
        if filtro_campo and filtro_valores:
            nome_filtro = DASHBOARD_FILTRO_CAMPOS.get(filtro_campo, filtro_campo)
            descricao += f", filtradas por {nome_filtro}: {', '.join(filtro_valores)}"
        if (
            agregacao == "soma"
            and campo_valor == "comissao"
            and configuracao.get("base_data") != "encerramento"
            and filtro_campo == "status"
            and filtro_valores
        ):
            descricao += (
                "; em Port + Refin vinculados, usa o status da Portabilidade "
                "e soma as duas comissões"
            )
        return descricao + "."

    formula = normalizar_formula_dashboard(configuracao, campo.get("tipo") or "numero")
    primeiro = nomes_indicadores.get(formula["primeiro"], formula["primeiro"] or "valor não definido")
    etapas = [f"começa com {primeiro}"]
    verbos = {
        "somar": "soma",
        "subtrair": "subtrai",
        "multiplicar": "multiplica por",
        "dividir": "divide por",
        "percentual_de": "divide por e multiplica o resultado por 100 usando",
        "variacao_percentual": "calcula a variação percentual em relação a",
        "media": "calcula a média com",
        "maior": "mantém o maior valor entre o resultado e",
        "menor": "mantém o menor valor entre o resultado e",
        "diferenca_absoluta": "calcula a diferença absoluta para",
    }
    for operacao in formula["operacoes"]:
        if operacao["operando_tipo"] == "indicador":
            operando = nomes_indicadores.get(operacao["indicador"], operacao["indicador"])
        elif operacao["operando_tipo"] == "percentual_fixo":
            operando = f"{operacao['valor_exibicao']}% ({formatar_valor_dashboard(operacao['valor'], 'numero')} no cálculo)"
        else:
            operando = formatar_valor_dashboard(operacao["valor"], "numero")
        verbo = verbos.get(operacao["operador"], operacao["operador"])
        etapas.append(f"depois {verbo} {operando}")
    descricao = "Cálculo sequencial: " + "; ".join(etapas)
    if formula["limitar_zero"]:
        descricao += "; se o resultado for negativo, exibe zero"
    return descricao + "."


def calcular_campos_dashboard(
    dados: dict[str, Any],
    mes: str,
    incluir_anteriores: bool = True,
) -> list[dict[str, Any]]:
    todos_campos = carregar_dashboard_campos()
    campos_por_id = {campo["id"]: campo for campo in todos_campos}
    cache: dict[str, float] = {}
    calculando: set[str] = set()

    def resolver(chave: str) -> float:
        if chave in cache:
            return cache[chave]
        if chave in DASHBOARD_INDICADORES_BASE:
            valor = float(dados.get(chave) or 0)
            cache[chave] = valor
            return valor
        if not chave.startswith("personalizado:"):
            return 0.0
        try:
            campo_id = int(chave.split(":", 1)[1])
        except (TypeError, ValueError):
            return 0.0
        campo = campos_por_id.get(campo_id)
        if not campo or chave in calculando:
            return 0.0
        calculando.add(chave)
        config = campo["configuracao"]
        if campo["modalidade"] == "manual":
            registro = get_db().execute(
                "SELECT valor FROM dashboard_valores_manuais WHERE campo_id = ? AND mes = ?",
                (campo_id, mes),
            ).fetchone()
            valor = float(registro["valor"] or 0) if registro else 0.0
        elif campo["modalidade"] == "agregado":
            valor = calcular_agregado_dashboard(config, mes, incluir_anteriores)
        elif campo["modalidade"] == "formula":
            formula = normalizar_formula_dashboard(config, campo["tipo"])
            valor = resolver(formula["primeiro"])
            for operacao in formula["operacoes"]:
                operando = (
                    resolver(operacao["indicador"])
                    if operacao["operando_tipo"] == "indicador"
                    else float(operacao["valor"] or 0)
                )
                operador = operacao["operador"]
                if operador == "somar":
                    valor += operando
                elif operador == "subtrair":
                    valor -= operando
                elif operador == "multiplicar":
                    valor *= operando
                elif operador == "dividir":
                    valor = (valor / operando) if operando else 0.0
                elif operador == "percentual_de":
                    valor = (valor / operando * 100) if operando else 0.0
                elif operador == "variacao_percentual":
                    valor = ((valor - operando) / operando * 100) if operando else 0.0
                elif operador == "media":
                    valor = (valor + operando) / 2
                elif operador == "maior":
                    valor = max(valor, operando)
                elif operador == "menor":
                    valor = min(valor, operando)
                elif operador == "diferenca_absoluta":
                    valor = abs(valor - operando)
            if formula["limitar_zero"]:
                valor = max(0.0, valor)
        else:
            valor = 0.0
        calculando.discard(chave)
        cache[chave] = valor
        return valor

    nomes_indicadores = {
        chave: info["nome"] for chave, info in DASHBOARD_INDICADORES_BASE.items()
    }
    nomes_indicadores.update({
        componente["chave"]: componente["nome"]
        for componente in carregar_dashboard_componentes()
        if componente["tipo"] == "metrica"
    })
    nomes_indicadores.update({
        f"personalizado:{campo['id']}": campo["nome"] for campo in todos_campos
    })
    resultado: list[dict[str, Any]] = []
    for campo in todos_campos:
        if not campo["ativo"]:
            continue
        item = dict(campo)
        item["valor"] = resolver(f"personalizado:{campo['id']}")
        item["valor_formatado"] = formatar_valor_dashboard(item["valor"], campo["tipo"])
        item["ajuda"] = ajuda_indicador_personalizado_dashboard(
            item,
            mes,
            nomes_indicadores,
            incluir_anteriores,
        )
        resultado.append(item)
    return resultado


@app.route("/dashboard")
def dashboard():
    mes = limpar_texto(request.args.get("mes")) or mes_atual()
    somente_mes = request.args.get("somente_mes") == "1"
    incluir_anteriores = not somente_mes
    dados = consulta_dashboard(mes, incluir_anteriores)
    dados_margem = consulta_dashboard_margem(mes, incluir_anteriores)
    componentes = carregar_dashboard_componentes(apenas_ativos=True)
    metricas_dashboard = []
    graficos_dashboard = []
    for componente in componentes:
        item = dict(componente)
        if item["tipo"] == "metrica":
            valor = dados.get(item["chave"], 0)
            item["valor"] = formatar_valor_dashboard(valor, item["valor_tipo"])
            item["ajuda"] = ajuda_indicador_padrao_dashboard(item["chave"], dados)
            metricas_dashboard.append(item)
        else:
            if item["tipo"] == "grafico_barras":
                item["itens"] = dados.get(item["dados_chave"], [])
            graficos_dashboard.append(item)
    return render_template(
        "dashboard.html",
        dados=dados,
        dados_margem=dados_margem,
        saldo_em_conta=dados["saldo_em_conta"],
        campos_dashboard=calcular_campos_dashboard(dados, mes, incluir_anteriores),
        metricas_dashboard=metricas_dashboard,
        graficos_dashboard=graficos_dashboard,
        somente_mes=somente_mes,
    )


@app.route("/dashboard/campos/<int:campo_id>/valor", methods=["POST"])
def atualizar_valor_dashboard(campo_id: int):
    campo = get_db().execute(
        "SELECT * FROM dashboard_campos WHERE id = ? AND modalidade = 'manual'",
        (campo_id,),
    ).fetchone()
    mes = limpar_texto(request.form.get("mes")) or mes_atual()
    somente_mes = "1" if request.form.get("somente_mes") == "1" else None
    if not campo:
        flash("O campo manual do Dashboard não foi encontrado.", "erro")
        return redirect(url_for("dashboard", mes=mes, somente_mes=somente_mes))
    valor_texto = limpar_texto(request.form.get("valor"))
    if not valor_texto:
        flash("Informe o valor do campo.", "erro")
        return redirect(url_for("dashboard", mes=mes, somente_mes=somente_mes))
    valor = parse_percentual(valor_texto) if campo["tipo"] == "percentual" else parse_moeda(valor_texto)
    get_db().execute(
        """INSERT INTO dashboard_valores_manuais (campo_id, mes, valor, atualizado_em)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(campo_id, mes) DO UPDATE
           SET valor = excluded.valor, atualizado_em = excluded.atualizado_em""",
        (campo_id, mes, valor, agora_iso()),
    )
    get_db().commit()
    flash("Valor mensal atualizado.", "ok")
    return redirect(url_for("dashboard", mes=mes, somente_mes=somente_mes))


@app.route("/dashboard/saldo", methods=["POST"])
def atualizar_saldo_dashboard():
    valor_informado = limpar_texto(request.form.get("saldo_em_conta"))
    if not valor_informado:
        flash("Informe o saldo em conta.", "erro")
    else:
        nome = vendedora_atual_nome()
        chave = "saldo_em_conta" if nome is None else f"saldo_em_conta:{nome}"
        get_db().execute(
            """INSERT INTO configuracoes (chave, valor, atualizado_em) VALUES (?, ?, ?)
               ON CONFLICT(chave) DO UPDATE SET valor = excluded.valor, atualizado_em = excluded.atualizado_em""",
            (chave, str(parse_moeda(valor_informado)), agora_iso()),
        )
        get_db().commit()
        flash("Saldo em conta atualizado.", "ok")
    mes = limpar_texto(request.form.get("mes")) or mes_atual()
    somente_mes = "1" if request.form.get("somente_mes") == "1" else None
    return redirect(url_for("dashboard", mes=mes, somente_mes=somente_mes))


@app.route("/exportar/csv")
def exportar_csv():
    sql, params, _ = filtros_sql()
    propostas = get_db().execute(
        f"SELECT * FROM propostas {sql} ORDER BY data_criacao DESC, id DESC", params
    ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    colunas = [desc[0] for desc in get_db().execute("SELECT * FROM propostas LIMIT 1").description if desc[0] != "banco_destino"]
    writer.writerow(colunas)
    for p in propostas:
        writer.writerow([p[c] for c in colunas])
    memoria = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(memoria, mimetype="text/csv", as_attachment=True, download_name="propostas_crm.csv")


@app.route("/exportar/xlsx")
def exportar_xlsx():
    sql, params, _ = filtros_sql()
    propostas = get_db().execute(
        f"SELECT * FROM propostas {sql} ORDER BY data_criacao DESC, id DESC", params
    ).fetchall()
    wb = Workbook()
    ws = wb.active
    ws.title = "Propostas"
    colunas = [desc[0] for desc in get_db().execute("SELECT * FROM propostas LIMIT 1").description if desc[0] != "banco_destino"]
    ws.append(colunas)
    for p in propostas:
        ws.append([p[c] for c in colunas])
    memoria = io.BytesIO()
    wb.save(memoria)
    memoria.seek(0)
    return send_file(memoria, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", as_attachment=True, download_name="propostas_crm.xlsx")


def normalizar_cabecalho(cabecalho: Any) -> str:
    texto = limpar_texto(cabecalho).lower()
    texto = texto.replace("ç", "c").replace("ã", "a").replace("õ", "o").replace("á", "a").replace("à", "a").replace("é", "e").replace("ê", "e").replace("í", "i").replace("ó", "o").replace("ô", "o").replace("ú", "u")
    texto = re.sub(r"[^a-z0-9]+", "_", texto).strip("_")
    aliases = {
        "nome_do_cliente": "nome",
        "cliente": "nome",
        "nb": "nb_matricula",
        "matricula": "nb_matricula",
        "nb_ou_matricula": "nb_matricula",
        "tipo": "tipo_cliente",
        "banco_origem": "banco_atual",
        "banco_atual": "banco_atual",
        "banco_portado": "banco_atual",
        "banco_a_ser_comprado": "banco_atual",
        "banco": "banco_digitado",
        "banco_digitado": "banco_digitado",
        "banco_de_digitacao": "banco_digitado",
        "digitado": "banco_digitado",
        "destino": "banco_digitado",
        "banco_destino": "banco_digitado",
        "promotora": "promotora",
        "promotora_responsavel": "promotora",
        "bloqueado": "beneficio_bloqueado",
        "beneficio_bloqueado": "beneficio_bloqueado",
        "beneficio": "beneficio_bloqueado",
        "valor": "troco",
        "saldo_valor": "troco",
        "parcela": "parcela_atual",
        "valor_da_parcela_atual": "parcela_atual",
        "valor_da_nova_parcela": "nova_parcela",
        "nova_parcela": "nova_parcela",
        "valor_de_troco": "troco",
        "comissao_percentual": "comissao_percentual",
        "percentual_comissao": "comissao_percentual",
        "percentual_da_comissao": "comissao_percentual",
        "porcentagem_comissao": "comissao_percentual",
        "porcentagem_da_comissao": "comissao_percentual",
        "comissao_%": "comissao_percentual",
        "comissao": "comissao",
        "comissão": "comissao",
        "valor_da_comissao": "comissao",
        "valor_da_comissão": "comissao",
        "pontos": "comissao",
        "comissao_prevista": "comissao",
        "saldo_pmt": "valor_caiu_promotora",
        "saldo_pmt_": "valor_caiu_promotora",
        "saldo_na_promotora": "valor_caiu_promotora",
        "valor_caiu_na_promotora": "valor_caiu_promotora",
        "caiu_na_promotora": "valor_caiu_promotora",
        "valor_caiu_promotora": "valor_caiu_promotora",
        "acerto": "valor_sacado",
        "acerto_na_facilita": "valor_sacado",
        "sacado": "valor_sacado",
        "valor_ja_foi_sacado": "valor_sacado",
        "valor_sacado": "valor_sacado",
        "margem": "margem_apos",
        "whatsapp": "telefone",
        "telefone_whatsapp": "telefone",
        "retorno": "data_retorno",
        "data_de_retorno": "data_retorno",
        "previsao_de_saldo": "data_retorno",
        "previsao_saldo": "data_retorno",
        "data_previsao_saldo": "data_retorno",
        "observacao": "observacoes",
        "obs": "observacoes",
        "motivo": "observacoes",
        "motivos": "observacoes",
        "quem_digitou": "responsavel",
        "numero_proposta": "numero_proposta",
        "n_proposta": "numero_proposta",
        "n_da_proposta": "numero_proposta",
        "proposta": "numero_proposta",
        "codigo_proposta": "numero_proposta",
        "numero_port": "numero_port_vinculada",
        "proposta_port": "numero_port_vinculada",
        "proposta_portabilidade": "numero_port_vinculada",
        "numero_proposta_port": "numero_port_vinculada",
        "numero_refin": "numero_refin_vinculada",
        "proposta_refin": "numero_refin_vinculada",
        "proposta_refinanciamento": "numero_refin_vinculada",
        "numero_proposta_refin": "numero_refin_vinculada",
        "dia": "data_criacao",
        "data": "data_criacao",
        "endereco": "endereco",
        "endereço": "endereco",
        "dados_bancarios": "dados_bancarios",
        "dados_bancarios_cliente": "dados_bancarios",
        "banco_cliente": "dados_bancarios",
        "conta_cliente": "dados_bancarios",
        "dados_da_conta": "dados_bancarios",
    }
    return aliases.get(texto, texto)


MESES_ABAS_IMPORTACAO = {
    "jan": 1,
    "janeiro": 1,
    "fev": 2,
    "fevereiro": 2,
    "mar": 3,
    "marco": 3,
    "abr": 4,
    "abril": 4,
    "mai": 5,
    "maio": 5,
    "jun": 6,
    "junh": 6,
    "junho": 6,
    "jul": 7,
    "julho": 7,
    "ago": 8,
    "agos": 8,
    "agosto": 8,
    "set": 9,
    "setembro": 9,
    "out": 10,
    "outubro": 10,
    "nov": 11,
    "novembro": 11,
    "dez": 12,
    "dezembro": 12,
}


def mes_ano_titulo_aba(titulo: Any) -> tuple[int | None, int | None]:
    """Reconhece títulos como AGOSTO, ago 25, agos 26 e março 2026."""
    texto = remover_acentos(limpar_texto(titulo)).casefold()
    tokens = re.findall(r"[a-z]+|\d{2,4}", texto)
    mes = next((MESES_ABAS_IMPORTACAO[token] for token in tokens if token in MESES_ABAS_IMPORTACAO), None)
    ano = None
    for token in tokens:
        if not token.isdigit():
            continue
        numero = int(token)
        if len(token) == 4 and 2000 <= numero <= 2100:
            ano = numero
            break
        if len(token) == 2:
            ano = 2000 + numero
            break
    return mes, ano


def localizar_cabecalho_importacao(ws: Any) -> tuple[int | None, list[str]]:
    for indice, possivel_header in enumerate(ws.iter_rows(min_row=1, max_row=10, values_only=True), start=1):
        headers = [normalizar_cabecalho(valor) for valor in possivel_header]
        if "nome" in headers and "cpf" in headers:
            return indice, headers
        # Em dez/2025 do modelo OF, a célula NOME foi substituída por um link.
        # A posição ainda é inequívoca: NOME fica imediatamente antes de CPF e
        # a mesma linha contém produto, valor e pontos.
        if {"cpf", "produto", "troco", "comissao"}.issubset(headers):
            indice_cpf = headers.index("cpf")
            if indice_cpf > 0:
                headers[indice_cpf - 1] = "nome"
                return indice, headers
    return None, []


def selecionar_aba_importacao_xlsx(wb: Any, mes_importacao: str) -> tuple[Any, int, list[str], str]:
    """Seleciona a aba do mês sem cair em abas auxiliares da planilha OF."""
    try:
        ano_desejado, mes_desejado = (int(parte) for parte in mes_importacao.split("-", 1))
    except (TypeError, ValueError):
        ano_desejado, mes_desejado = date.today().year, date.today().month

    candidatas: list[tuple[Any, int, list[str], int | None, int | None]] = []
    total_abas_mensais = 0
    for ws in wb.worksheets:
        mes_aba, ano_aba = mes_ano_titulo_aba(ws.title)
        if mes_aba is not None:
            total_abas_mensais += 1
        header_idx, headers = localizar_cabecalho_importacao(ws)
        if header_idx is not None:
            candidatas.append((ws, header_idx, headers, mes_aba, ano_aba))

    exatas = [
        item
        for item in candidatas
        if item[3] == mes_desejado and item[4] == ano_desejado
    ]
    sem_ano = [
        item
        for item in candidatas
        if item[3] == mes_desejado and item[4] is None
    ]
    if exatas or sem_ano:
        ws, header_idx, headers, _, _ = (exatas or sem_ano)[0]
        return ws, header_idx, headers, "OF mensal"

    # Em arquivos com várias abas mensais, nunca usa outra aba por aproximação:
    # isso evita importar AGENDAMENTO, MARGEM AUMENTO ou um mês incorreto.
    if total_abas_mensais >= 2:
        raise ValueError(
            f"Não encontrei uma aba correspondente a {nome_mes_pt(mes_importacao).title()} de {ano_desejado}."
        )

    genericas = [item for item in candidatas if "data_criacao" in item[2]]
    if not genericas:
        genericas = [item for item in candidatas if "status" in item[2]]
    if not genericas:
        raise ValueError("Não encontrei uma aba com as colunas NOME/CLIENTE e CPF.")

    ws, header_idx, headers, _, _ = genericas[0]
    return ws, header_idx, headers, "padrão CRM"


def selecionar_abas_importacao_completa_xlsx(
    wb: Any,
    ano_referencia: int | None = None,
) -> list[tuple[Any, int, list[str], str, str]]:
    """Retorna todas as abas mensais válidas com o período de cada uma.

    Abas auxiliares podem conter nomes de meses no título (por exemplo,
    ``gasto agos``), mas não entram porque não possuem NOME/CLIENTE e CPF.
    """
    candidatas: list[tuple[Any, int, list[str], int, int | None]] = []
    for ws in wb.worksheets:
        mes_aba, ano_aba = mes_ano_titulo_aba(ws.title)
        if mes_aba is None:
            continue
        header_idx, headers = localizar_cabecalho_importacao(ws)
        if header_idx is not None:
            candidatas.append((ws, header_idx, headers, mes_aba, ano_aba))

    if not candidatas:
        raise ValueError("Não encontrei abas mensais com as colunas NOME/CLIENTE e CPF.")

    ano_padrao = ano_referencia or date.today().year
    resultado: list[tuple[Any, int, list[str], str, str]] = []
    for indice, (ws, header_idx, headers, mes_aba, ano_aba) in enumerate(candidatas):
        if ano_aba is None:
            anterior = next(
                (
                    (item[3], item[4])
                    for item in reversed(candidatas[:indice])
                    if item[4] is not None
                ),
                None,
            )
            posterior = next(
                (
                    (item[3], item[4])
                    for item in candidatas[indice + 1:]
                    if item[4] is not None
                ),
                None,
            )
            if anterior:
                mes_anterior, ano_anterior = anterior
                ano_aba = int(ano_anterior) + (1 if mes_aba < mes_anterior else 0)
            elif posterior:
                mes_posterior, ano_posterior = posterior
                ano_aba = int(ano_posterior) - (1 if mes_aba > mes_posterior else 0)
            else:
                ano_aba = ano_padrao

        periodo = f"{int(ano_aba):04d}-{mes_aba:02d}"
        resultado.append((ws, header_idx, headers, "OF mensal", periodo))
    return resultado


def data_planilha_no_mes(valor: Any, mes_importacao: str) -> str:
    """Converte dia, DATA/ASO ou data completa para uma data ISO do mês escolhido."""
    data_iso = parse_data_iso(valor)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_iso):
        ano_data = int(data_iso[:4])
        if 2000 <= ano_data <= 2100:
            return data_iso

    if isinstance(valor, (int, float)) and float(valor) > 31:
        try:
            return (datetime(1899, 12, 30) + timedelta(days=float(valor))).strftime("%Y-%m-%d")
        except (OverflowError, ValueError):
            pass

    texto = texto_planilha(valor)
    match = re.match(r"\s*(\d{1,2})(?:\D|$)", texto)
    dia = int(match.group(1)) if match else 1
    try:
        ano, mes = (int(parte) for parte in mes_importacao.split("-", 1))
        ultimo_dia = calendar.monthrange(ano, mes)[1]
        return date(ano, mes, min(max(dia, 1), ultimo_dia)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return agora_iso()


def linha_xlsx_para_importacao(
    row: tuple[Any, ...],
    headers: list[str],
    mes_importacao: str,
    modelo: str,
) -> dict[str, Any]:
    dados: dict[str, Any] = {"_modelo_importacao": modelo}
    observacoes: list[str] = []
    data_origem: Any = None

    for indice, header in enumerate(headers):
        valor = row[indice] if indice < len(row) else None
        if valor in (None, ""):
            continue
        if not header:
            # No modelo OF, a coluna imediatamente anterior a DATA/ASO identifica
            # a responsável (por exemplo, ASO ou TATY).
            if indice + 1 < len(headers) and headers[indice + 1] == "data_aso":
                dados.setdefault("responsavel", texto_planilha(valor))
            # A primeira aba histórica usa a primeira coluna sem título apenas
            # para o dia do mês, seguida diretamente por CLIENTE.
            elif modelo == "OF mensal" and indice == 0 and len(headers) > 1 and headers[1] == "nome":
                data_origem = valor
            continue
        if header in {"data_aso", "data_criacao"}:
            data_origem = valor
            continue
        if header == "observacoes":
            texto = texto_planilha(valor)
            if texto and texto not in observacoes:
                observacoes.append(texto)
            continue
        if header in {"senha_gov", "login_digitador"}:
            continue
        if header not in dados or dados[header] in (None, ""):
            dados[header] = valor

    if observacoes:
        dados["observacoes"] = " | ".join(observacoes)
    dados["data_criacao"] = data_planilha_no_mes(data_origem, mes_importacao)

    if texto_planilha(dados.get("banco_atual")).strip().upper() in {"0", "0.0", "O"}:
        dados["banco_atual"] = ""

    produto_original = texto_planilha(dados.get("produto"))
    if not limpar_texto(dados.get("status")) and "PAGO" in remover_acentos(produto_original).upper():
        dados["status"] = "PAGO"

    telefone_principal = texto_planilha(dados.get("telefone"))
    if not telefone_principal:
        dados["telefone"] = texto_planilha(dados.get("tel_reserva"))
    dados.pop("tel_reserva", None)

    troco = parse_moeda(dados.get("troco"))
    comissao = parse_moeda(dados.get("comissao"))
    if troco > 0 and comissao > 0 and not limpar_texto(dados.get("comissao_percentual")):
        dados["comissao_percentual"] = round((comissao / troco) * 100, 6)
    return dados




def localizar_coluna_contatos(headers: list[Any], candidatos: set[str]) -> int | None:
    """Localiza coluna por cabeçalho normalizado, aceitando variações como TELEFONE1 e TELEFONE 1."""
    for idx, header in enumerate(headers):
        normalizado = normalizar_cabecalho(header)
        compactado = re.sub(r"[^a-z0-9]", "", normalizado)
        if normalizado in candidatos or compactado in candidatos:
            return idx
    return None


def normalizar_telefone_contato(valor: Any) -> str:
    """Mantém apenas dígitos e adiciona DDI 55 quando ainda não estiver presente."""
    digitos = re.sub(r"\D", "", limpar_texto(valor))
    if not digitos:
        return ""
    if digitos.startswith("0055") and len(digitos) in (14, 15):
        digitos = digitos[2:]
    # Evita duplicar o DDI se a base já vier com 55 no início.
    if digitos.startswith("55") and len(digitos) >= 12:
        return digitos
    return f"55{digitos}"


def linhas_contatos_convertidas(arquivo: Any) -> tuple[list[dict[str, str]], int]:
    """Lê CSV/XLSX e retorna linhas no modelo: nome, numero.

    A base original deve ter NOME e TELEFONE1/TELEFONE 1. Telefones vazios são ignorados.
    """
    filename = (arquivo.filename or "").lower()
    linhas: list[dict[str, str]] = []
    total_lidas = 0

    if filename.endswith(".csv"):
        conteudo = arquivo.read().decode("utf-8-sig", errors="replace")
        sample = conteudo[:4096]
        primeira_linha = sample.splitlines()[0] if sample else ""
        delimiter = max((";", "\t", ","), key=primeira_linha.count)
        reader = csv.reader(io.StringIO(conteudo), delimiter=delimiter)
        rows = list(reader)
        if not rows:
            return [], 0
        headers = rows[0]
        idx_nome = localizar_coluna_contatos(headers, {"nome"})
        idx_tel = localizar_coluna_contatos(headers, {"telefone1", "telefone_1"})
        if idx_nome is None or idx_tel is None:
            raise ValueError("Não encontrei as colunas NOME e TELEFONE1/TELEFONE 1 no arquivo.")
        for row in rows[1:]:
            if not any(limpar_texto(campo) for campo in row):
                continue
            total_lidas += 1
            nome = limpar_texto(row[idx_nome] if idx_nome < len(row) else "").strip('"')
            numero = normalizar_telefone_contato(row[idx_tel] if idx_tel < len(row) else "")
            if nome and numero:
                linhas.append({"nome": nome, "numero": numero})
        return linhas, total_lidas

    if filename.endswith(".xlsx"):
        wb = load_workbook(arquivo, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return [], 0
        header_idx = None
        idx_nome = idx_tel = None
        for i, possivel_header in enumerate(rows[:10]):
            nome_idx = localizar_coluna_contatos(list(possivel_header), {"nome"})
            tel_idx = localizar_coluna_contatos(list(possivel_header), {"telefone1", "telefone_1"})
            if nome_idx is not None and tel_idx is not None:
                header_idx = i
                idx_nome = nome_idx
                idx_tel = tel_idx
                break
        if header_idx is None or idx_nome is None or idx_tel is None:
            raise ValueError("Não encontrei as colunas NOME e TELEFONE1/TELEFONE 1 no arquivo.")
        for row in rows[header_idx + 1:]:
            if not any(limpar_texto(campo) for campo in row):
                continue
            total_lidas += 1
            nome = limpar_texto(row[idx_nome] if idx_nome < len(row) else "").strip('"')
            numero = normalizar_telefone_contato(row[idx_tel] if idx_tel < len(row) else "")
            if nome and numero:
                linhas.append({"nome": nome, "numero": numero})
        return linhas, total_lidas

    raise ValueError("Formato inválido. Use CSV ou XLSX.")


def gerar_excel_contatos_convertidos(linhas: list[dict[str, str]]) -> io.BytesIO:
    wb = Workbook()
    ws = wb.active
    ws.title = "Contatos"
    ws.append(["nome", "numero"])
    for row in linhas:
        ws.append([row["nome"], row["numero"]])
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 18
    for cell in ws["B"]:
        cell.number_format = "@"
    memoria = io.BytesIO()
    wb.save(memoria)
    memoria.seek(0)
    return memoria


@app.route("/importar", methods=["POST"])
def importar():
    arquivo = request.files.get("arquivo")
    if not arquivo or not arquivo.filename:
        flash("Selecione um arquivo CSV ou XLSX.", "erro")
        return redirect(url_for("index"))

    nome = arquivo.filename.lower()
    escopo_importacao = limpar_texto(request.form.get("escopo_importacao")).lower() or "mes"
    if escopo_importacao not in {"mes", "todas"}:
        escopo_importacao = "mes"
    mes_importacao = limpar_texto(request.form.get("mes_importacao")) or mes_atual()
    linhas: list[dict[str, Any]] = []
    modelo_importacao = "CSV padrão"
    aba_importada = ""
    abas_importadas: list[str] = []
    periodos_importados: list[str] = []
    try:
        if nome.endswith(".csv"):
            if escopo_importacao == "todas":
                raise ValueError("A opção Planilha inteira está disponível somente para arquivos XLSX.")
            conteudo = arquivo.read().decode("utf-8-sig")
            sample = conteudo[:2048]
            delimiter = ";" if sample.count(";") >= sample.count(",") else ","
            reader = csv.DictReader(io.StringIO(conteudo), delimiter=delimiter)
            for row in reader:
                linhas.append({normalizar_cabecalho(k): v for k, v in row.items()})
        elif nome.endswith(".xlsx"):
            wb = load_workbook(arquivo, data_only=True, read_only=True)
            if escopo_importacao == "todas":
                try:
                    ano_referencia = int(mes_importacao.split("-", 1)[0])
                except (TypeError, ValueError):
                    ano_referencia = date.today().year
                selecoes = selecionar_abas_importacao_completa_xlsx(wb, ano_referencia)
            else:
                ws, header_idx, headers, modelo_importacao = selecionar_aba_importacao_xlsx(wb, mes_importacao)
                selecoes = [(ws, header_idx, headers, modelo_importacao, mes_importacao)]

            for ws, header_idx, headers, modelo_importacao, periodo_aba in selecoes:
                abas_importadas.append(ws.title)
                periodos_importados.append(periodo_aba)
                for row in ws.iter_rows(min_row=header_idx + 1, values_only=True):
                    linha = linha_xlsx_para_importacao(row, headers, periodo_aba, modelo_importacao)
                    if any(
                        valor not in (None, "")
                        for chave, valor in linha.items()
                        if not chave.startswith("_") and chave != "data_criacao"
                    ):
                        linhas.append(linha)
            if len(abas_importadas) == 1:
                aba_importada = abas_importadas[0]
        else:
            flash("Formato inválido. Use CSV ou XLSX.", "erro")
            return redirect(url_for("index"))
    except Exception as exc:
        flash(f"Erro ao ler arquivo: {exc}", "erro")
        return redirect(url_for("index"))

    linhas_filtradas = (
        linhas
        if escopo_importacao == "todas"
        else [row for row in linhas if linha_no_mes(row, mes_importacao)]
    )

    importadas = 0
    ignoradas_mes = len(linhas) - len(linhas_filtradas)
    ignoradas_sem_cpf = 0
    db = get_db()
    for row in linhas_filtradas:
        nome_cliente = limpar_texto(row.get("nome"))
        if not nome_cliente:
            continue
        cpf_importado = formatar_cpf(texto_planilha(row.get("cpf")))
        if row.get("_modelo_importacao") == "OF mensal" and not cpf_importado:
            ignoradas_sem_cpf += 1
            continue
        status_original = limpar_texto(row.get("status"))
        status = normalizar_status_importacao(status_original)
        produto_importado = normalizar_produto_importacao(row.get("produto"))
        funil_importado = funil_do_produto(produto_importado)
        if not status_valido(status, funil_importado):
            status = status_padrao(funil_importado)
        banco_digitado_importado = texto_planilha(row.get("banco_digitado"))
        banco_destino_importado = ""
        nb_importado = normalizar_matricula(texto_planilha(row.get("nb_matricula")))
        bloqueio_informado = limpar_texto(row.get("beneficio_bloqueado"))
        beneficio_bloqueado_importado = (
            normalizar_bloqueado(bloqueio_informado)
            if bloqueio_informado
            else beneficio_bloqueado_global(nb_importado)
        )
        agora = agora_iso()
        data_criacao_importada = parse_data_iso(row.get("data_criacao")) or agora
        dados_cliente_importados = reaproveitar_cadastro_cliente({
            "nome": nome_cliente,
            "cpf": cpf_importado,
            "nb_matricula": nb_importado,
            "telefone": texto_planilha(row.get("telefone")),
            "tipo_cliente": texto_planilha(row.get("tipo_cliente")),
            "endereco": texto_planilha(row.get("endereco")),
            "dados_bancarios": texto_planilha(row.get("dados_bancarios")),
        })
        cursor = db.execute(
            """
            INSERT INTO propostas (
                cliente_id, nome, cpf, nb_matricula, numero_proposta, numero_port_vinculada, numero_refin_vinculada, tipo_cliente, banco_atual, banco_destino, banco_digitado, produto,
                promotora, beneficio_bloqueado, valor_caiu_promotora, valor_sacado, data_verificacao, parcela_atual, nova_parcela, troco, comissao_percentual, comissao, margem_apos, status, responsavel,
                telefone, endereco, dados_bancarios, data_criacao, data_atualizacao, data_encerramento, proxima_acao, data_retorno, observacoes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                salvar_cliente_dos_dados(dados_cliente_importados),
                nome_cliente,
                cpf_importado,
                nb_importado,
                texto_planilha(row.get("numero_proposta")),
                texto_planilha(row.get("numero_port_vinculada")),
                texto_planilha(row.get("numero_refin_vinculada")),
                texto_planilha(dados_cliente_importados.get("tipo_cliente")),
                texto_planilha(row.get("banco_atual")),
                banco_destino_importado,
                banco_digitado_importado,
                produto_importado,
                texto_planilha(row.get("promotora")),
                beneficio_bloqueado_importado,
                normalizar_sim_nao(row.get("valor_caiu_promotora")),
                normalizar_sim_nao(row.get("valor_sacado")),
                hoje_iso(),
                parse_moeda(row.get("parcela_atual")),
                parse_moeda(row.get("nova_parcela")),
                parse_moeda(row.get("troco")),
                parse_percentual(row.get("comissao_percentual")),
                parse_moeda(row.get("comissao")),
                limpar_texto(row.get("margem_apos")),
                status,
                normalizar_vendedora(row.get("responsavel")),
                texto_planilha(dados_cliente_importados.get("telefone")),
                texto_planilha(dados_cliente_importados.get("endereco")),
                texto_planilha(dados_cliente_importados.get("dados_bancarios")),
                data_criacao_importada,
                agora,
                data_criacao_importada if status_encerrado(status) else None,
                texto_planilha(row.get("proxima_acao")),
                parse_data_iso(row.get("data_retorno")) or extrair_data_do_status(limpar_texto(row.get("status")), row.get("data_criacao")),
                texto_planilha(row.get("observacoes")),
            ),
        )
        sincronizar_beneficio_bloqueado(
            nb_importado,
            beneficio_bloqueado_importado,
            cursor.lastrowid,
            agora,
        )
        registrar_historico(cursor.lastrowid, None, status, "Proposta importada")
        observacao_importada = texto_planilha(row.get("observacoes"))
        if observacao_importada:
            registrar_anotacao(cursor.lastrowid, observacao_importada, agora)
        db.commit()
        importadas += 1

    complemento = f" Ignoradas por mês diferente: {ignoradas_mes}." if ignoradas_mes else ""
    if ignoradas_sem_cpf:
        complemento += f" Ignoradas sem CPF: {ignoradas_sem_cpf}."
    if escopo_importacao == "todas" and abas_importadas:
        periodo_inicial = min(periodos_importados)
        periodo_final = max(periodos_importados)
        origem = f" de {len(abas_importadas)} aba(s) mensais ({periodo_inicial} a {periodo_final})"
        referencia = " da planilha inteira"
    else:
        origem = f" da aba '{aba_importada}' ({modelo_importacao})" if aba_importada else ""
        referencia = f", referentes a {mes_importacao}"
    flash(f"Importação concluída: {importadas} proposta(s){origem}{referencia}.{complemento}", "ok")
    return redirect(url_for("index"))


if __name__ == "__main__":
    os.environ.setdefault("FLASK_ENV", "development")
    with app.app_context():
        preparar_aplicacao()
    app.run(host="0.0.0.0", port=5000, debug=False)
