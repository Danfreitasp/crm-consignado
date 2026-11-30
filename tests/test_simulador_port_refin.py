"""Regressões financeiras sem abrir o banco operacional."""
import ast
import calendar
import importlib.util
import json
import math
import os
import re
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from pathlib import Path
from typing import Any
from unittest.mock import patch

source = ast.parse((Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8"))
namespace = {"Any": Any, "calendar": calendar, "date": date, "timedelta": timedelta, "math": math, "re": re,
             "Decimal": Decimal, "InvalidOperation": InvalidOperation, "ROUND_HALF_UP": ROUND_HALF_UP, "getcontext": getcontext,
             "limpar_texto": lambda value: str(value or "").strip(),
             "normalizar_matricula": lambda value: str(value or "").strip(),
             "codigo_especie_beneficio_inss": lambda _: "",
             "br_moeda": lambda value: f"R$ {value:.2f}",
             "montar_mensagem_simulador_port_refin": lambda *_: ""}
constants = {"INSS_PORT_REFIN_TABELAS", "INSS_PORT_REFIN_TABELAS_ATIVAS",
             "INSS_PORT_REFIN_ERRO_TABELA_INDISPONIVEL",
             "INSS_PORT_REFIN_FATORES_LIQUIDOS", "INSS_PORT_REFIN_FATORES_MESMO_DIA",
             "INSS_PORT_REFIN_FATORES_DOIS_DIAS", "INSS_PORT_REFIN_FATORES_NEW_CORBAN_20261105",
             "INSS_PORT_REFIN_REFERENCIA_20261130", "INSS_PORT_REFIN_TAXA_MAXIMA_PORTABILIDADE",
             "INSS_DIA_BENEFICIO_PADRAO"}
functions = {"datas_simulador_quali", "dias_fluxo_quali", "dias_fluxo_cabe_no_calendario", "coeficiente_fluxo_quali",
             "decimal_simulador", "centavos_simulador", "taxa_fluxo_quali",
             "parcelas_restantes_pelo_saldo", "calcular_simulador_port_refin", "celula_extrato",
             "dados_beneficiario_extrato"}
nodes = [node for node in source.body
         if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets))
         or (isinstance(node, ast.FunctionDef) and node.name in functions)]
exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), namespace)
calcular = namespace["calcular_simulador_port_refin"]


def calcular_historico(dados):
    # Reproduz regressões do catálogo de referência, inclusive de tabelas que
    # foram inativadas por divergências na conferência mais recente.
    with patch.dict(namespace, INSS_PORT_REFIN_TABELAS_ATIVAS=namespace["INSS_PORT_REFIN_TABELAS"]):
        return calcular(dados)


class PortRefinTest(unittest.TestCase):
    def test_parcelas_restantes_pelo_saldo_compara_com_newcorban(self):
        restantes = namespace["parcelas_restantes_pelo_saldo"]
        self.assertEqual(restantes(531.30, 20634.59, 2.14, 96), 84)
        self.assertEqual(restantes(531.30, 19283.83, 2.14, 96), 71)
        self.assertEqual(restantes(500, 2500, 0, 96), 5)
        self.assertIsNone(restantes(100, 6000, 2.14, 96))
        self.assertIsNone(restantes(0, 1000, 2.14, 96))

    def test_contrato_aberto_no_newcorban_mantem_12_de_96(self):
        result = calcular_historico(dict(
            tabela_port_refin="675", parcela_atual=531.30, nova_parcela=531.30,
            saldo_quitacao=19283.83, prazo_contrato=96, parcelas_pagas=12,
            taxa_contrato_atual=2.37, data_simulacao="2026-11-05",
            data_refinanciamento="2026-11-05", primeiro_vencimento_port="2027-01-05",
            primeiro_vencimento_refin="2027-01-05",
        ))
        self.assertEqual(result["parcelas_abertas"], 84)
        self.assertAlmostEqual(result["taxa_portabilidade"], 2.2598, delta=.0001)
        self.assertEqual(result["valor_contrato"], 24060.44)
        # O troco do New Corban para esta simulação é R$ 4.615,93.
        self.assertAlmostEqual(result["troco"], 4615.93, delta=.03)
        self.assertIn("Taxa máxima da portabilidade", " ".join(result["avisos"]))
        self.assertTrue(result["operacao_viavel"])
        self.assertFalse(result["pode_inserir_proposta"])

    def test_tabelas_novas_reproduzem_resultados_newcorban_0511(self):
        esperado = {
            "675": (4615.93, "2027-01-05", "2026-11-05"), "676": (4795.46, "2027-01-05", "2026-11-05"),
            "677": (5068.87, "2027-01-05", "2026-11-05"), "678": (5253.91, "2027-01-05", "2026-11-05"),
            "680": (3351.73, "2027-04-05", "2026-11-10"), "681": (3534.55, "2027-04-05", "2026-11-10"),
            "682": (3813.05, "2027-04-05", "2026-11-10"), "683": (4001.61, "2027-04-05", "2026-11-10"),
            "679": (5535.74, "2027-01-05", "2026-11-05"), "684": (4288.89, "2027-04-05", "2026-11-10"),
        }
        for codigo, (troco, primeiro_vencimento, data_liberacao) in esperado.items():
            with self.subTest(tabela=codigo):
                result = calcular_historico(dict(
                    tabela_port_refin=codigo, parcela_atual=531.30, nova_parcela=531.30,
                    saldo_quitacao=19283.83, prazo_contrato=96, parcelas_pagas=12,
                    taxa_contrato_atual=2.37, data_simulacao="2026-11-05",
                    data_refinanciamento=data_liberacao, primeiro_vencimento_port="2027-01-05",
                    primeiro_vencimento_refin=primeiro_vencimento,
                ))
                self.assertAlmostEqual(result["troco"], troco, delta=.01)
                self.assertEqual(result["parcelas_abertas"], 84)
                self.assertIn("Taxa máxima da portabilidade", " ".join(result["avisos"]))
                self.assertTrue(result["operacao_viavel"])

    def test_newcorban_0710_fluxo_padrao_e_todas_taxas(self):
        for codigo, esperado in [("679", 4992.18), ("678", 4653.48),
                                 ("677", 4431.08), ("676", 4102.50), ("675", 3886.73)]:
            with self.subTest(tabela=codigo):
                result = calcular_historico(dict(tabela_port_refin=codigo, parcela_atual=638.48,
                                      saldo_quitacao=24882.19, prazo_contrato=84, parcelas_pagas=25,
                                      data_simulacao="2026-10-07", data_refinanciamento="2026-10-07",
                                      dia_pagamento_beneficio=7))
                self.assertEqual(result["troco"], esperado)
                self.assertEqual(result["saldo_considerado"], 24882.19)
                self.assertTrue(result["operacao_viavel"])

    def test_variacao_da_parcela_na_tabela_648(self):
        for parcela, esperado in [(900, 16886.12), (1000, 21434.13)]:
            result = calcular_historico(dict(tabela_port_refin="679", parcela_atual=638.48,
                                  nova_parcela=parcela, saldo_quitacao=24882.19,
                                  prazo_contrato=84, parcelas_pagas=25, data_simulacao="2026-10-07",
                                  data_refinanciamento="2026-10-07", dia_pagamento_beneficio=7))
            self.assertEqual(result["troco"], esperado)

    def test_calibracao_newcorban_3011_reproduz_dois_saldos(self):
        esperados = {
            "677": (2247.56, 1204.39), "687": (3265.46, 2222.28),
            "688": (3476.66, 2433.48), "689": (3690.50, 2647.31),
            "694": (1964.25, 921.84), "695": (2179.70, 1137.30),
            "696": (2397.91, 1355.50),
        }
        for codigo, trocos in esperados.items():
            for saldo, troco in zip((23475.44, 24556.19), trocos):
                with self.subTest(tabela=codigo, saldo=saldo):
                    dados = dict(tabela_port_refin=codigo, parcela_atual=567.34,
                                 saldo_quitacao=saldo, prazo_contrato=96, parcelas_pagas=8,
                                 data_simulacao="2026-11-30")
                    resultado = calcular(dados)
                    self.assertEqual(resultado["troco"], troco)
                    self.assertEqual(dados["primeiro_vencimento_port"], "2027-01-25")
                    if saldo == 24556.19:
                        self.assertAlmostEqual(resultado["taxa_portabilidade"], 1.78, places=2)

    def test_tabela_688_fica_dentro_da_tolerancia_em_cenario_independente(self):
        dados = dict(tabela_port_refin="688", parcela_atual=1020.61, nova_parcela=1020.61,
                     saldo_quitacao=48075.37, prazo_contrato=96, parcelas_pagas=12,
                     data_simulacao="2026-11-30")
        troco_observado_no_newcorban = 616.32
        resultado = calcular(dados)
        self.assertAlmostEqual(resultado["troco"], troco_observado_no_newcorban, delta=20)
        self.assertTrue(resultado["pode_inserir_proposta"])

    def test_calibracao_3011_respeita_dia_do_beneficio_e_datas_informadas(self):
        dados = dict(tabela_port_refin="687", parcela_atual=567.34, saldo_quitacao=24556.19,
                     prazo_contrato=96, parcelas_pagas=8, data_simulacao="2026-11-30",
                     dia_pagamento_beneficio=20, data_refinanciamento="2026-12-04")
        resultado = calcular(dados)
        self.assertEqual(dados["data_refinanciamento"], "2026-12-04")
        self.assertEqual(dados["primeiro_vencimento_port"], "2026-12-20")
        self.assertNotEqual(resultado["troco"], 2222.28)

    def test_datas_sugeridas_calendario_e_referencia(self):
        datas = namespace["datas_simulador_quali"](date(2026, 10, 7))
        self.assertEqual(datas["data_refinanciamento"], "2026-10-09")
        # Sem vencimento importado, a simulação usa o dia da própria referência
        # (limitado ao dia 25) e sugere a liberação dois dias úteis depois.
        self.assertEqual(datas["primeiro_vencimento_port"], "2026-11-07")
        self.assertEqual(datas["primeiro_vencimento_refin"], "2026-12-07")
        self.assertEqual(namespace["datas_simulador_quali"](date(2027, 12, 31))["primeiro_vencimento_port"], "2028-01-25")
        self.assertEqual(namespace["datas_simulador_quali"](date(2027, 12, 31))["primeiro_vencimento_refin"], "2028-02-25")
        self.assertEqual(namespace["datas_simulador_quali"](date(2027, 12, 31), 31)["primeiro_vencimento_port"], "2028-01-31")
        # O dia do benefício prevalece sobre o dia da referência.
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 10, 27), 25)["primeiro_vencimento_refin"], "2026-12-25")
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 10, 7), 7)["primeiro_vencimento_port"], "2026-11-07")
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 10, 7), 7)["primeiro_vencimento_refin"], "2026-12-07")
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 10, 7), 0)["primeiro_vencimento_refin"], "2026-12-07")
        self.assertEqual(namespace["datas_simulador_quali"](date(2027, 12, 31), 31)["primeiro_vencimento_refin"], "2028-02-29")
        # A liberação do refinanciamento acompanha o ciclo do benefício: dois
        # dias úteis depois do pagamento. O valor fica estável dentro do mês.
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 11, 3), 3)["data_refinanciamento"], "2026-11-05")
        self.assertEqual(namespace["datas_simulador_quali"](date(2026, 10, 27), 25)["data_refinanciamento"], "2026-10-27")

    def test_saldo_automatico_pela_taxa_atual_reproduz_banco(self):
        resultado = calcular_historico(dict(tabela_port_refin="675", parcela_atual=400, saldo_quitacao=16111,
                                  taxa_contrato_atual=1.85, saldo_automatico="on", prazo_contrato=96, parcelas_pagas=12,
                                  data_simulacao="2026-11-03", dia_pagamento_beneficio=3))
        self.assertEqual(resultado["saldo_quitacao"], 16985.43)
        self.assertEqual(resultado["saldo_corban"], 16111)
        self.assertTrue(resultado["saldo_automatico"])
        self.assertEqual(resultado["valor_contrato"], 18136.54)
        self.assertEqual(resultado["troco"], 1092.61)

    def test_banco_pan_0311_com_dia_3(self):
        """Banco em 03/11/2026: portabilidade em 03/12 e refin em 03/01."""
        resultado = calcular_historico(dict(tabela_port_refin="675", parcela_atual=400, saldo_quitacao=16985.43,
                                  prazo_contrato=96, parcelas_pagas=12, data_simulacao="2026-11-03",
                                  data_refinanciamento="2026-11-05", dia_pagamento_beneficio=3,
                                  primeiro_vencimento_port="2026-12-03",
                                  primeiro_vencimento_refin="2027-01-03"))
        self.assertEqual(resultado["valor_contrato"], 18136.54)
        self.assertAlmostEqual(resultado["taxa_portabilidade"], 1.824, delta=.001)
        self.assertEqual(resultado["troco"], 1092.61)
        # Sem informar dia nem liberação, o CRM deriva o ciclo da própria
        # simulação: 03/11 + dois dias úteis = 05/11; vencimentos no dia 3.
        padrao = calcular_historico(dict(tabela_port_refin="675", parcela_atual=400, saldo_quitacao=16985.43,
                               prazo_contrato=96, parcelas_pagas=12, data_simulacao="2026-11-03",
                               ))
        self.assertEqual(padrao["valor_contrato"], 18136.54)
        self.assertAlmostEqual(padrao["taxa_portabilidade"], 1.824, delta=.001)
        self.assertEqual(padrao["troco"], 1092.61)

    def test_trocos_pan_todas_as_tabelas_com_liberacao_em_dois_dias(self):
        esperados = {
            "675": (0.02205492, 1092.61),
            "676": (0.02188624, 1227.70),
            "677": (0.02163428, 1433.41),
            "678": (0.02146702, 1572.66),
            "679": (0.02121719, 1784.70),
        }
        for codigo, (coeficiente, troco) in esperados.items():
            with self.subTest(tabela=codigo):
                resultado = calcular_historico(dict(tabela_port_refin=codigo, parcela_atual=400,
                                          saldo_quitacao=16111, saldo_automatico="on",
                                          taxa_contrato_atual=1.85, prazo_contrato=96,
                                          parcelas_pagas=12, data_simulacao="2026-11-03"))
                self.assertEqual(resultado["saldo_quitacao"], 16985.43)
                self.assertEqual(resultado["coeficiente"], coeficiente)
                self.assertEqual(resultado["troco"], troco)

    def test_saldo_bmg_permanece_fixo_ao_alternar_tabelas(self):
        esperados = {"676": 1853.19, "677": 2126.43, "678": 2311.37,
                     "679": 2593.03}
        for codigo, troco in esperados.items():
            with self.subTest(tabela=codigo):
                resultado = calcular_historico(dict(tabela_port_refin=codigo, parcela_atual=531.30,
                                          saldo_quitacao=22330.94, saldo_automatico="on",
                                          taxa_contrato_atual=1.85, prazo_contrato=96,
                                          parcelas_pagas=14, data_simulacao="2026-11-03"))
                self.assertEqual(resultado["saldo_quitacao"], 22330.94)
                self.assertAlmostEqual(resultado["troco"], troco, delta=.03)

    def test_dia_do_beneficio_reproduz_banco_2512(self):
        """Banco Quali em 27/10/2026: vencimento em 25/12 gera contrato de 24.714,31."""
        esperado = dict(tabela_port_refin="675", parcela_atual=545.26, saldo_quitacao=21249.31,
                        prazo_contrato=84, parcelas_pagas=59,
                        data_simulacao="2026-10-27", data_refinanciamento="2026-10-27")
        # Sem informar o dia, o padrão do banco já produz o mesmo resultado.
        padrao = calcular_historico(esperado)
        self.assertEqual(padrao["coeficiente"], 0.02206252)
        self.assertEqual(padrao["valor_contrato"], 24714.31)
        self.assertAlmostEqual(padrao["troco"], 3348.49, delta=.10)
        self.assertIsNone(padrao["taxa_portabilidade"])
        self.assertFalse(padrao["pode_inserir_proposta"])
        informado = calcular_historico(dict(esperado, dia_pagamento_beneficio=25))
        self.assertEqual(informado["valor_contrato"], padrao["valor_contrato"])
        self.assertEqual(informado["troco"], padrao["troco"])

    def test_extrato_informa_dia_do_pagamento_do_beneficio(self):
        texto = "\n".join([
            "HISTÓRICO DE EMPRÉSTIMO CONSIGNADO",
            "MARIA DA SILVA",
            "Benefício 32 - APOSENTADORIA POR IDADE",
            "N.º Benefício: 123.456.789-0",
            "Pago em: 25/09/2026",
            "Não é pensão alimentícia",
            "Meio: Conta Corrente",
            "Agência: 0001",
            "Conta Corrente: 12345-6",
        ])
        dados = namespace["dados_beneficiario_extrato"](texto)
        self.assertEqual(dados["dia_pagamento_beneficio"], "25")
        self.assertNotIn("Banco:", dados["dados_bancarios"])

    def dados(self, **changes):
        dados = dict(tabela_port_refin="679", parcela_atual=786.73, saldo_quitacao=36977.65,
                     prazo_contrato=96, parcelas_pagas=14, descontos_banco=None,
                     data_simulacao="2026-09-30", data_refinanciamento="2026-10-03",
                     primeiro_vencimento_port="2026-11-25", primeiro_vencimento_refin="2026-12-25")
        dados.update(changes)
        return dados

    def test_exemplo_banco_sem_troco_nao_libera_proposta(self):
        result = calcular_historico(self.dados())
        self.assertEqual(result["valor_contrato"], 36556.84)
        self.assertEqual(result["saldo_considerado"], 37030.65)
        self.assertEqual(result["troco"], -473.81)
        self.assertFalse(result["operacao_viavel"])
        self.assertEqual(result["comissao_refinanciamento"], 0)

    def test_simulacao_com_troco_calcula_comissao_do_refinanciamento(self):
        result = calcular_historico(self.dados(parcela_atual=484.52, saldo_quitacao=22338.04, parcelas_pagas=17))
        self.assertEqual(result["valor_contrato"], 22514.10)
        self.assertEqual(result["troco"], 139.21)
        self.assertTrue(result["operacao_viavel"])
        self.assertEqual(result["comissao_refinanciamento"], 2.09)

    def test_parcelas_e_taxas_conferidas_no_newcorban(self):
        for parcela, esperado in [(800, 137.98), (900, 4627.96), (1000, 9117.93)]:
            with self.subTest(parcela=parcela):
                self.assertEqual(calcular_historico(self.dados(nova_parcela=parcela))["troco"], esperado)
        for codigo, esperado in [("679", 4627.96), ("678", 4148.03), ("677", 3832.94), ("676", 3367.44), ("675", 3061.77)]:
            with self.subTest(tabela=codigo):
                self.assertEqual(calcular_historico(self.dados(tabela_port_refin=codigo, nova_parcela=900))["troco"], esperado)

    def test_descontos_manuais_substituem_estimativa_e_zero_e_explicito(self):
        self.assertEqual(calcular_historico(self.dados(nova_parcela=800, descontos_banco=53))["troco"], 142.80)
        self.assertEqual(calcular_historico(self.dados(nova_parcela=800, descontos_banco=0))["troco"], 195.80)
        self.assertFalse(calcular_historico(self.dados(nova_parcela=800, descontos_banco=-53))["operacao_viavel"])

    def test_todas_tabelas_atualizam_quitacao_integral(self):
        for codigo in namespace["INSS_PORT_REFIN_TABELAS"]:
            with self.subTest(tabela=codigo):
                self.assertEqual(calcular_historico(self.dados(tabela_port_refin=codigo))["saldo_considerado"], 37030.65)

    def test_catalogo_da_lista_qualibanking_3011(self):
        esperado = {
            "675": 4.50, "676": 3.00, "677": 2.50, "678": 1.75, "679": 1.50, "680": 5.00,
            "681": 3.60, "682": 3.00, "683": 2.25, "684": 2.00, "686": 1.00, "687": 1.00,
            "688": 0.80, "689": 0.50, "690": 3.50, "691": 3.00, "692": 2.00, "693": 1.50,
            "694": 1.50, "695": 1.30, "696": 1.00, "697": 4.00, "698": 3.50, "699": 2.50,
        }
        tabelas = namespace["INSS_PORT_REFIN_TABELAS"]
        self.assertEqual({codigo: tabela["comissao_percentual"] for codigo, tabela in tabelas.items()}, esperado)
        for codigo, tabela in tabelas.items():
            with self.subTest(tabela=codigo):
                self.assertEqual(tabela["prazo"], 108)
                for fator in ("LIQUIDOS", "MESMO_DIA", "DOIS_DIAS"):
                    self.assertIn(tabela["taxa"], namespace[f"INSS_PORT_REFIN_FATORES_{fator}"])

    def test_faixas_e_carencias_nas_tabelas_qualibanking(self):
        tabelas = namespace["INSS_PORT_REFIN_TABELAS"]
        com_carencia = {"680", "681", "682", "683", "684", "693", "694", "695", "696", "697", "698", "699"}
        saldo_minimo_6_mil = {"675", "676", "677", "680", "681", "682"}
        faixa_2_a_6_mil = {"690", "691", "692", "697", "698", "699"}
        for codigo, tabela in tabelas.items():
            with self.subTest(tabela=codigo):
                self.assertEqual(tabela.get("carencia_dias", 0), 90 if codigo in com_carencia else 0)
                if codigo in faixa_2_a_6_mil:
                    self.assertEqual(tabela["saldo_minimo"], 2000)
                    self.assertEqual(tabela["saldo_maximo"], 5999.99)
                else:
                    self.assertEqual(tabela["saldo_minimo"], 6000 if codigo in saldo_minimo_6_mil else 8000)
                    self.assertNotIn("saldo_maximo", tabela)

    def test_limites_da_tabela_de_saldo_ate_5999(self):
        for saldo, valido in ((1999.99, False), (2000, True), (5999.99, True), (6000, False)):
            with self.subTest(saldo=saldo):
                resultado = calcular_historico(self.dados(tabela_port_refin="697", saldo_quitacao=saldo))
                self.assertEqual(resultado["operacao_viavel"], valido)
        self.assertTrue(calcular_historico(self.dados(tabela_port_refin="680", saldo_quitacao=6000))["operacao_viavel"])

    def test_todas_as_tabelas_ativas_reproduzem_a_referencia_de_30_11(self):
        saldo_maior = {
            "675": 718.29, "676": 910.96, "677": 1204.39, "678": 1403.01, "679": 1705.53,
            "680": -632.17, "681": -429.15, "682": -119.84, "683": 86.59, "684": 394.97,
            "686": 2013.67, "687": 2222.28, "688": 2433.48, "689": 2647.31,
            "693": 709.10, "694": 921.84, "695": 1137.30, "696": 1355.50,
        }
        saldo_menor = {
            "690": 555.77, "691": 598.23, "692": 662.88,
            "697": 262.94, "698": 306.16, "699": 372.01,
        }
        self.assertEqual(set(namespace["INSS_PORT_REFIN_TABELAS_ATIVAS"]), saldo_maior.keys() | saldo_menor.keys())
        casos = (
            (saldo_maior, 24556.19, 567.34, 567.34, 8),
            (saldo_menor, 5000, 115.52, 125, 12),
            ({"680": 722.34, "681": 929.80, "682": 1245.89, "683": 1459.93},
             24556.19, 567.34, 600, 8),
            ({"690": 555.50, "691": 597.95, "692": 662.60, "697": 262.65,
              "698": 305.88, "699": 371.73}, 5000, 115.52, 125, 8),
        )
        for trocos, saldo, parcela, nova_parcela, pagas in casos:
            for codigo, esperado in trocos.items():
                with self.subTest(tabela=codigo, parcelas_pagas=pagas, nova_parcela=nova_parcela):
                    dados = dict(tabela_port_refin=codigo, data_simulacao="2026-11-30",
                                 saldo_quitacao=saldo, parcela_atual=parcela, nova_parcela=nova_parcela,
                                 prazo_contrato=96, parcelas_pagas=pagas)
                    resultado = calcular(dados)
                    self.assertEqual(resultado["tabela_codigo"], codigo)
                    self.assertAlmostEqual(resultado["troco"], esperado, delta=20)
                    self.assertEqual(dados["primeiro_vencimento_port"], "2027-01-25")
                    liberacao = "2026-12-05" if codigo in {"684", "693", "694", "695", "696"} else "2026-12-03"
                    self.assertEqual(dados["data_refinanciamento"], liberacao)

    def test_tabela_retirada_nao_e_aceita_como_calculo_livre(self):
        for codigo, prazo in (("633", 108), ("648", 108), ("649", 108), ("658", 96)):
            with self.subTest(tabela=codigo):
                resultado = calcular(self.dados(tabela_port_refin=codigo, novo_prazo=prazo,
                                                coeficiente_port_refin=0.022345265366,
                                                nova_parcela=1000))
                self.assertFalse(resultado["operacao_viavel"])
                self.assertEqual(len(resultado["erros"]), 1)
                self.assertIn("A tabela Quali informada não está disponível", resultado["erros"][0])

    def test_taxa_do_refinanciamento_nao_substitui_taxa_atual_no_saldo(self):
        dados = dict(parcela_atual=567.34, saldo_quitacao=24556.19, prazo_contrato=96,
                     parcelas_pagas=8, data_simulacao="2026-11-30", saldo_automatico="on")
        for codigo in ("677", "687", "689", "696"):
            with self.subTest(tabela=codigo):
                resultado = calcular(dict(dados, tabela_port_refin=codigo))
                self.assertEqual(resultado["saldo_quitacao"], 24556.19)
                self.assertFalse(resultado["saldo_automatico"])
                self.assertIn("O saldo informado foi mantido", " ".join(resultado["avisos"]))
                resultado = calcular(dict(dados, tabela_port_refin=codigo, taxa_contrato_atual=1.99))
                self.assertEqual(resultado["saldo_quitacao"], 23475.44)
                self.assertTrue(resultado["saldo_automatico"])
                self.assertEqual(resultado["saldo_corban"], 24556.19)

    def test_taxa_maxima_bloqueia_proposta_sem_ocultar_troco(self):
        dados = dict(tabela_port_refin="689", parcela_atual=567.34, prazo_contrato=96,
                     parcelas_pagas=8, data_simulacao="2026-11-30")
        acima = calcular(dict(dados, saldo_quitacao=23475.44))
        self.assertEqual(acima["troco"], 3690.50)
        self.assertTrue(acima["operacao_viavel"])
        self.assertFalse(acima["pode_inserir_proposta"])
        dentro = calcular(dict(dados, saldo_quitacao=24556.19))
        self.assertEqual(dentro["troco"], 2647.31)
        self.assertTrue(dentro["pode_inserir_proposta"])

    def test_saldo_acima_da_soma_das_parcelas_nao_gera_oferta(self):
        dados = self.dados(tabela_port_refin="677", parcela_atual=100, nova_parcela=600,
                          prazo_contrato=96, parcelas_pagas=12, saldo_quitacao=20000)
        resultado = calcular(dados)
        self.assertIn("O saldo para quitação não pode exceder a soma das parcelas restantes.",
                      resultado["erros"])
        self.assertEqual(resultado["troco"], 0)
        self.assertFalse(resultado["pode_inserir_proposta"])

    def test_saldo_igual_a_soma_das_parcelas_tem_taxa_zero(self):
        resultado = calcular(self.dados(tabela_port_refin="677", parcela_atual=100,
                                        nova_parcela=600, prazo_contrato=96,
                                        parcelas_pagas=12, saldo_quitacao=8400))
        self.assertEqual(resultado["taxa_portabilidade"], 0)
        self.assertEqual(resultado["saldo_considerado"], 8400)
        self.assertTrue(resultado["pode_inserir_proposta"])

    def test_data_invalida_nao_produz_coeficiente_nominal_nem_troco(self):
        resultado = calcular(self.dados(tabela_port_refin="689", data_simulacao="invalida",
                                       coeficiente_port_refin=.02))
        self.assertEqual(resultado["valor_contrato"], 0)
        self.assertEqual(resultado["troco"], 0)
        self.assertEqual(resultado["coeficiente"], 0)
        self.assertFalse(resultado["pode_inserir_proposta"])

    def test_valores_arredondam_meio_centavo_no_motor_financeiro(self):
        resultado = calcular(self.dados(tabela_port_refin="", nova_parcela="100.005",
                                       saldo_quitacao="10.005", coeficiente_port_refin=".1",
                                       descontos_banco="0.005", novo_prazo=12))
        self.assertEqual(resultado["nova_parcela"], 100.01)
        self.assertEqual(resultado["saldo_quitacao"], 10.01)
        self.assertEqual(resultado["valor_contrato"], 1000.10)
        self.assertEqual(resultado["descontos_banco"], .01)
        self.assertEqual(resultado["troco"], 990.08)

    def test_calculo_livre_e_margem_negativa(self):
        result = calcular(self.dados(tabela_port_refin="", coeficiente_port_refin=.02, novo_prazo=108,
                                    descontos_banco=53, margem_disponivel_importada=-100, deduzir_negativo="sim"))
        self.assertEqual(result["nova_parcela"], 686.73)
        self.assertEqual(result["valor_contrato"], 34336.5)
        self.assertEqual(result["troco"], -2694.15)

    def test_datas_invalidas_e_parcelas_restantes_obrigatorias(self):
        for changes in [dict(data_refinanciamento="2026-09-29"), dict(primeiro_vencimento_refin="2026-10-02"),
                        dict(data_simulacao="inválida"), dict(parcelas_pagas=96)]:
            with self.subTest(changes=changes):
                self.assertFalse(calcular_historico(self.dados(**changes))["operacao_viavel"])
                self.assertTrue(calcular_historico(self.dados(**changes))["erros"])

    def test_fluxo_ajusta_fim_de_mes_e_ano_bissexto(self):
        dias = namespace["dias_fluxo_quali"](date(2028, 1, 31), date(2028, 1, 1), 3)
        self.assertEqual(dias, [30, 59, 90])
        padrao = calcular_historico(self.dados())
        alterado = calcular_historico(self.dados(primeiro_vencimento_refin="2027-01-25"))
        self.assertLess(alterado["valor_contrato"], padrao["valor_contrato"])


class PortRefinRotasTest(unittest.TestCase):
    def setUp(self):
        pasta = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "CRM_DATABASE": str(pasta / "crm.db"),
            "CRM_ANEXOS_DIR": str(pasta / "anexos"),
        }))
        spec = importlib.util.spec_from_file_location(
            "crm_simulador_port_refin_teste", Path(__file__).resolve().parents[1] / "app.py"
        )
        self.crm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.crm)
        self.crm.app.config["TESTING"] = True
        self.cliente = self.crm.app.test_client()

    def dados(self, **mudancas):
        return dict({
            "modo_simulacao": "port_refin", "tabela_port_refin": "689",
            "parcela_atual": "567,34", "saldo_quitacao": "24.556,19",
            "prazo_contrato": "96", "parcelas_pagas": "8",
            "data_simulacao": "2026-11-30", "banco_atual": "PAN",
        }, **mudancas)

    def previa(self, dados, status=200):
        resposta = self.cliente.post("/api/simulador-inss/previa-port-refin", data=dados)
        self.assertEqual(resposta.status_code, status)
        return resposta.get_json()

    def test_previa_e_pagina_reproduzem_o_mesmo_resultado_bancario(self):
        dados = self.dados()
        previa = self.previa(dados)
        resultado = previa["resultado"]
        self.assertEqual(resultado["troco"], 2647.31)
        self.assertEqual(resultado["coeficiente"], .02075188)
        self.assertTrue(resultado["pode_inserir_proposta"])
        self.assertNotIn("mensagem", resultado)
        self.assertEqual(previa["datas"]["data_refinanciamento"], "2026-12-03")
        pagina = self.cliente.post("/simulador-inss", data=dados).get_data(as_text=True)
        self.assertIn("R$ 2.647,31", pagina)
        self.assertIn("0.02075188", pagina)

    def test_datas_explicitas_sao_preservadas_e_carencia_troca_sugestoes(self):
        manual = self.previa(self.dados(primeiro_vencimento_port="2027-01-20"))
        self.assertEqual(manual["datas"]["primeiro_vencimento_port"], "2027-01-20")
        self.assertEqual(manual["datas"]["data_refinanciamento"], "2026-12-03")
        com_carencia = self.previa(self.dados(tabela_port_refin="696", primeiro_vencimento_port="2027-01-20"))
        self.assertEqual(com_carencia["datas"]["primeiro_vencimento_port"], "2027-01-20")
        self.assertEqual(com_carencia["datas"]["primeiro_vencimento_refin"], "2027-05-25")
        self.assertEqual(com_carencia["datas"]["data_refinanciamento"], "2026-12-05")
        pagina = self.cliente.post("/simulador-inss", data=self.dados(
            primeiro_vencimento_port="2027-01-20"
        )).get_data(as_text=True)
        self.assertIn('name="datas_port_refin_informadas" value="primeiro_vencimento_port"', pagina)

    def test_tabela_desconhecida_limita_previa_e_nao_exibe_coeficiente_livre(self):
        previa = self.previa(self.dados(tabela_port_refin="648", taxa_nova="1,68",
                                       coeficiente_port_refin="0,02"), 422)
        self.assertIn("não está disponível", previa["erro"])
        self.assertNotIn("resultado", previa)

    def test_previa_trata_numeros_invalidos_e_limites_do_calendario(self):
        livre = self.previa(self.dados(tabela_port_refin="", taxa_nova="NaN", prazo_contrato="Infinity",
                                       saldo_quitacao="1e308", parcelas_pagas="-Infinity"))
        self.assertEqual(livre["taxa_nova"], 0)
        self.assertEqual(livre["resultado"]["saldo_quitacao"], 0)
        ativa = self.previa(self.dados(data_simulacao="9999-12-30"))
        self.assertFalse(ativa["resultado"]["pode_inserir_proposta"])
        self.assertEqual(ativa["resultado"]["coeficiente"], 0)

    def test_limite_da_taxa_impede_gravacao_individual(self):
        dados = self.dados(saldo_quitacao="23.475,44")
        self.assertEqual(self.previa(dados)["resultado"]["troco"], 3690.50)
        resposta = self.cliente.post("/simulador-inss/criar-proposta", data=dados)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("Taxa máxima da portabilidade", resposta.get_data(as_text=True))
        with self.crm.app.app_context():
            total = self.crm.get_db().execute("SELECT COUNT(*) FROM propostas").fetchone()[0]
        self.assertEqual(total, 0)

    def test_lote_preserva_saldo_e_dia_de_cada_oferta(self):
        # A primeira oferta imita abas antigas que não transportavam as duas
        # preferências. A segunda tem seu próprio dia e origem do saldo.
        base = {
            "parcelaAtual": 567.34, "saldo": 24556.19, "prazoContrato": 96, "parcelasPagas": 8,
            "taxaContratoAtual": 1.99, "tabelaPortRefin": "689", "dataSimulacao": "2026-11-30",
        }
        ofertas = [
            dict(base, contrato="PAN · 901"),
            dict(base, contrato="PAN · 902", saldo=0, saldoEntrada=24556.19,
                 saldoAutomatico=True, diaBeneficio=20, taxaContratoAtual=1.85),
        ]
        original = self.crm.calcular_simulador_port_refin
        entradas = []
        def capturar(dados):
            entradas.append(dados.copy())
            return original(dados)
        with patch.object(self.crm, "calcular_simulador_port_refin", side_effect=capturar):
            resposta = self.cliente.post("/simulador-inss/criar-proposta", data=self.dados(
                saldo_automatico="on", dia_pagamento_beneficio="3", ofertas_port_refin=json.dumps(ofertas),
            ))
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual([entrada["dia_pagamento_beneficio"] for entrada in entradas], [0, 20])
        self.assertEqual([entrada["saldo_automatico"] for entrada in entradas], ["", "on"])
        self.assertEqual([entrada["saldo_quitacao"] for entrada in entradas], [24556.19, 24556.19])
        with self.crm.app.app_context():
            gravadas = self.crm.get_db().execute(
                "SELECT observacoes FROM propostas WHERE produto = 'Portabilidade com Refinanciamento' ORDER BY id"
            ).fetchall()
        self.assertEqual(len(gravadas), 2)
        self.assertIn("R$ 2.647,31", gravadas[0][0])
        self.assertIn("2026-12-20", gravadas[1][0])


if __name__ == "__main__":
    unittest.main()
