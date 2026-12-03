# Simulador de Portabilidade + Refinanciamento Quali

Leia este guia antes de alterar o catálogo, os coeficientes, o calendário, o troco ou a criação de propostas do Simulador INSS. A referência deste levantamento é o commit `fbb37f0` e as cotações do NewCorban de **30/11/2026**.

## Como usar as evidências

- **Regra implementada e testada** significa que o comportamento é reproduzível pelo código e pelos testes do CRM.
- **Observado no NewCorban** significa que o portal exibiu o valor, aviso ou condição no cenário indicado.
- **Inferido** significa que o modelo reproduziu as cotações sem confirmação direta dos valores intermediários, das datas efetivas ou das regras internas do banco.

Em um novo ajuste, investigue **mês e datas primeiro**. Compare casos com os mesmos dados e só então examine coeficiente, atualização de saldo e descontos separadamente.

## Onde o cálculo acontece

| Componente | Responsabilidade |
|---|---|
| [app.py](../app.py) | Catálogo e tabelas ativas, regras de calendário, motor financeiro e validações. |
| `POST /api/simulador-inss/previa-port-refin` | Prévia do mesmo motor usado no cálculo e na inclusão de propostas. O navegador envia os campos necessários ao cálculo, sem CPF, nome, telefone, matrícula ou número do contrato. |
| `GET/POST /simulador-inss` e `POST /simulador-inss/criar-proposta` | Tela, cálculo explícito, proposta individual e lote. O servidor recalcula os dados da proposta. Em lote, cada oferta leva seu saldo de entrada, opção de recálculo, dia do benefício e datas. |
| [static/script.js](../static/script.js) | Preenche a tela com a prévia do servidor, descarta respostas antigas e bloqueia o uso da oferta enquanto recalcula. Também implementa o filtro visual de carência. |
| [static/portal_import.js](../static/portal_import.js) | Preenche os dados importados do Sistemacorban e limpa os campos do contrato anterior ao trocar a seleção. A importação fornece dados do contrato. |
| [templates/simulador_inss.html](../templates/simulador_inss.html) | Seletor de tabelas, datas, campos avançados e resultados. O botão exibe um grupo de carência por vez e usa `carencia_dias` para separar as opções de 90 dias. |
| [tests/test_simulador_port_refin.py](../tests/test_simulador_port_refin.py) | Regressões financeiras, matriz de 30/11 e testes Flask com SQLite temporário. |
| [tests/test_extrato_competencia.py](../tests/test_extrato_competencia.py) | Regressões da contagem de parcelas no extrato. |

O catálogo da portabilidade, os fatores líquidos e as referências históricas ficam em constantes `INSS_PORT_REFIN_*` de `app.py`. A configuração SQLite `simulador_inss_novo_coeficientes` pertence ao **Empréstimo novo**. A seção **Margem de Aumento** é independente.

## Fórmulas efetivamente testadas no CRM

Use taxas mensais em decimal nas fórmulas. Por exemplo, 1,80% a.m. corresponde a `0,018`. `R2` representa arredondamento monetário para duas casas decimais, com `Decimal` e `ROUND_HALF_UP`.

### Saldo-base e parcelas

- Parcelas abertas `n = max(0, prazo original − parcelas pagas)`.
- No saldo automático, com taxa **do contrato original** positiva, `saldo-base = R2(parcela atual × [1 − (1 + taxa original)^(-n)] / taxa original)`.
- Com saldo automático desligado ou sem taxa original positiva, o motor mantém o saldo informado ou importado. O valor recebido da origem permanece disponível para conferência.
- O extrato conta as parcelas a partir da competência inicial, limitado ao prazo do contrato e considerando o dia do pagamento ou primeiro desconto quando disponível. Se o PDF vier sem taxa, o leitor usa 1,50% a.m. como **estimativa identificada** para o saldo do extrato.
- A nova parcela usa o valor informado ou a parcela atual. Com dedução de margem negativa habilitada, o motor usa `max(0, parcela atual − |margem negativa|)`.

### Coeficiente do refinanciamento e taxa efetiva da portabilidade

Para uma tabela Quali ativa, o código da tabela determina taxa de refinanciamento, prazo, carência e comissão. A taxa e o prazo junto ao calendário geram o coeficiente. O prazo de refinanciamento do catálogo de 30/11 é 108 meses.

```text
C = 1 / Σ (1 + taxa nova)^(-dias até cada parcela do refinanciamento / 30)
Bruto = R2(nova parcela / C)

Saldo-base = parcela atual × Σ (1 + j)^(-dias até cada parcela portada / 30)
Saldo atualizado = R2(saldo-base × (1 + j)^(dias entre as duas etapas / 30))
```

A primeira soma usa os vencimentos do refinanciamento e conta dias desde sua liberação. A segunda usa as parcelas abertas que serão portadas e conta dias desde a data-base da simulação. O CRM encontra `j` por bisseção. São dias corridos com base 30. O valor exibido do coeficiente tem oito casas decimais. O bruto usa o coeficiente calculado antes dessa formatação.

O campo histórico `coeficiente` no catálogo tem valor de referência. O motor tabulado calcula o coeficiente pelos vencimentos e interrompe o cálculo quando as datas são inválidas. Em **Cálculo livre**, o coeficiente informado tem precedência. Com apenas taxa mensal e prazo, calcula-se pela anuidade mensal `C = taxa / [1 − (1 + taxa)^(-prazo)]`. O cálculo livre parte do saldo-base e tem fator líquido 1.

Se o saldo-base igualar a soma das parcelas abertas, a taxa efetiva é zero. Se exceder essa soma, fica sem taxa efetiva não negativa e o CRM bloqueia a proposta. Em D+0, o sistema pode preservar a prévia financeira com o saldo-base, pois a capitalização entre etapas é zero. Em D>0, esse cenário fica sem troco utilizável.

### Troco e comissão

```text
Diferença bruta = Bruto − Saldo atualizado
Troco automático = R2(Diferença bruta × fator líquido), quando a diferença é positiva
Troco automático = Diferença bruta, quando a diferença é zero ou negativa
Desconto total estimado = Bruto − Saldo-base − Troco automático
Troco com desconto informado = Bruto − Saldo-base − Desconto total informado

Comissão de portabilidade = Saldo-base × comissão percentual / 100
Comissão de refinanciamento = max(0, troco) × comissão percentual / 100
Comissão total = soma das duas comissões antes do seu arredondamento de exibição
```

O campo avançado de desconto informado espera o **total em relação ao saldo-base**, incluindo atualização e encargos. Em branco ativa a estimativa. Zero é um desconto explícito. Desconto negativo impede a oferta.

Os fatores líquidos são **empíricos** e separados do coeficiente. O motor prioriza o fator por código de **30/11** quando a data-base, a liberação e ambos os vencimentos coincidem. Depois considera a referência de **05/11**, para seus códigos e datas aplicáveis, e as famílias históricas de liberação no mesmo dia, em dois dias corridos ou nos demais casos. Confira as constantes no código antes de aplicar um fator. As taxas 1,66%, 1,68% e 1,70% usam como estimativa fora da referência o fator de 1,72% no fluxo correspondente.

### Elegibilidade

O CRM distingue `operacao_viavel`, que depende do cálculo e das validações locais, de `pode_inserir_proposta`, que também exige comissão definida e taxa efetiva da portabilidade até **1,85% a.m.**. O NewCorban exibiu a prévia, mas impediu selecionar a oferta acima desse teto nos casos observados. Essa taxa efetiva é a taxa `j` da portabilidade. A taxa nominal do refinanciamento vem da tabela.

As faixas de saldo no catálogo usam limites inclusivos. O portal pode aplicar outros critérios. Consulte as particularidades abaixo antes de usar a prévia como indicação de elegibilidade.

## Calendário

### Sugestão padrão implementada

1. Use a data da simulação como data-base. O dia do ciclo vem do pagamento do benefício, quando informado. Sem esse dado, use o dia da data-base limitado ao dia 25.
2. Sugira o primeiro vencimento da portabilidade no mês seguinte e o do refinanciamento no segundo mês seguinte. Ajuste ao último dia disponível no mês quando necessário.
3. Sugira a liberação para dois dias úteis depois do dia do ciclo no mês da data-base, com piso na própria data-base. A contagem implementada exclui sábado e domingo.
4. Para carência padrão, some os 90 **dias corridos** ao primeiro vencimento do refinanciamento. Os demais vencimentos seguem mensalmente o dia do primeiro vencimento, ajustando o fim de mês.
5. Preserve datas explícitas. O primeiro vencimento da portabilidade deve ser posterior à data-base. O do refinanciamento deve ser posterior à liberação, que deve ser na data-base ou depois.

Essas regras descrevem a sugestão do CRM, inclusive nos meses sem cotações de referência. A agenda bancária e feriados precisam de evidência própria.

### Referências datadas do NewCorban

- **07/10/2026 e 03/11/2026.** Os testes históricos cobrem liberação no mesmo dia e em dois dias corridos, respectivamente. O exemplo de 03/11 com pagamento no dia 3 usa liberação em 05/11, primeiro vencimento portado em 03/12 e primeiro vencimento do refinanciamento em 03/01.
- **05/11/2026.** Referência histórica com fatores por tabela e liberação em D+0 ou D+5 conforme `dias_liberacao_20261105`. Os testes preservam as cotações registradas com suas datas. Use os códigos atuais correspondentes aos produtos equivalentes do catálogo antigo.
- **30/11/2026.** Calendário **inferido**, com primeiro vencimento da portabilidade em **25/01/2027**. Sem carência, use liberação em **03/12/2026** e primeiro vencimento do refinanciamento em **25/02/2027**. Com carência, o vencimento inferido é **25/05/2027**. A liberação é **03/12/2026** para 680–683 e 697–699 e **05/12/2026** para 684 e 693–696. O ajuste automático serve apenas para essa data-base com dia do benefício ausente ou igual a 25. As datas fornecidas pelo operador têm precedência. O dia 05/12 é uma data efetiva do modelo inferido, sem confirmação de que o banco desembolse em um sábado.

## Catálogo e cotação de referência de 30/11

As 24 tabelas têm prazo de 108 meses. A lista de comissões de **30/11/2026** sustenta o catálogo abaixo. Para comparar trocos, use saldo fixo, desconto automático, nenhuma margem negativa, dia do benefício em branco e o calendário acima.

- **Saldo maior.** Saldo-base de R$ 24.556,19, parcela atual e nova de R$ 567,34, prazo original de 96 e 8 pagas. Taxa do contrato original informada de 1,85%. Para reprodução, pode-se usar o saldo fixo ou o saldo automático com os mesmos dados.
- **Saldo menor.** Saldo-base fixo de R$ 5.000,00, parcela atual de R$ 115,52, nova de R$ 125,00, prazo original de 96 e 12 pagas.

| Código | Taxa a.m. | Comissão | Saldo devedor | Carência | Liberação inferida | Troco NewCorban | Troco CRM |
|---:|---:|---:|---|---:|---|---:|---:|
| 675 | 1,85% | 4,50% | A partir de R$ 6.000,00 | Sem | 03/12/2026 | R$ 718,29 | R$ 718,29 |
| 676 | 1,83% | 3,00% | A partir de R$ 6.000,00 | Sem | 03/12/2026 | R$ 910,96 | R$ 910,96 |
| 677 | 1,80% | 2,50% | A partir de R$ 6.000,00 | Sem | 03/12/2026 | R$ 1.204,39 | R$ 1.204,39 |
| 678 | 1,78% | 1,75% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 1.403,01 | R$ 1.403,02 |
| 679 | 1,75% | 1,50% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 1.705,53 | R$ 1.705,53 |
| 680 | 1,85% | 5,00% | A partir de R$ 6.000,00 | 90 dias | 03/12/2026 | −R$ 632,17 | −R$ 632,18 |
| 681 | 1,83% | 3,60% | A partir de R$ 6.000,00 | 90 dias | 03/12/2026 | −R$ 429,15 | −R$ 429,15 |
| 682 | 1,80% | 3,00% | A partir de R$ 6.000,00 | 90 dias | 03/12/2026 | −R$ 119,84 | −R$ 119,84 |
| 683 | 1,78% | 2,25% | A partir de R$ 8.000,00 | 90 dias | 03/12/2026 | R$ 86,59 | R$ 86,59 |
| 684 | 1,75% | 2,00% | A partir de R$ 8.000,00 | 90 dias | 05/12/2026 | R$ 394,97 | R$ 394,97 |
| 686 | 1,72% | 1,00% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 2.013,67 | R$ 2.013,68 |
| 687 | 1,70% | 1,00% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 2.222,28 | R$ 2.222,28 |
| 688 | 1,68% | 0,80% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 2.433,48 | R$ 2.433,48 |
| 689 | 1,66% | 0,50% | A partir de R$ 8.000,00 | Sem | 03/12/2026 | R$ 2.647,31 | R$ 2.647,31 |
| 690 | 1,85% | 3,50% | R$ 2.000,00 a R$ 5.999,99 | Sem | 03/12/2026 | R$ 555,77 | R$ 555,78 |
| 691 | 1,83% | 3,00% | R$ 2.000,00 a R$ 5.999,99 | Sem | 03/12/2026 | R$ 598,23 | R$ 598,23 |
| 692 | 1,80% | 2,00% | R$ 2.000,00 a R$ 5.999,99 | Sem | 03/12/2026 | R$ 662,88 | R$ 662,88 |
| 693 | 1,72% | 1,50% | A partir de R$ 8.000,00 | 90 dias | 05/12/2026 | R$ 709,10 | R$ 709,10 |
| 694 | 1,70% | 1,50% | A partir de R$ 8.000,00 | 90 dias | 05/12/2026 | R$ 921,84 | R$ 921,84 |
| 695 | 1,68% | 1,30% | A partir de R$ 8.000,00 | 90 dias | 05/12/2026 | R$ 1.137,30 | R$ 1.137,30 |
| 696 | 1,66% | 1,00% | A partir de R$ 8.000,00 | 90 dias | 05/12/2026 | R$ 1.355,50 | R$ 1.355,50 |
| 697 | 1,85% | 4,00% | R$ 2.000,00 a R$ 5.999,99 | 90 dias | 03/12/2026 | R$ 262,94 | R$ 262,93 |
| 698 | 1,83% | 3,50% | R$ 2.000,00 a R$ 5.999,99 | 90 dias | 03/12/2026 | R$ 306,16 | R$ 306,15 |
| 699 | 1,80% | 2,50% | R$ 2.000,00 a R$ 5.999,99 | 90 dias | 03/12/2026 | R$ 372,01 | R$ 372,01 |

**Condições observadas no portal**

- **680–682.** O portal informou troco mínimo de R$ 50 ao rejeitar os três cenários com troco negativo. Com nova parcela de R$ 600 no mesmo contrato, retornou cotações positivas. Os números negativos servem para conferir a matemática e a recusa.
- **683.** O portal informou troco mínimo de R$ 100 no cenário de R$ 86,59. Com nova parcela de R$ 600, retornou R$ 1.459,93 sem aquele aviso.
- **688.** Um contrato independente mostrou R$ 616,32. O motor estimou R$ 616,31. A tabela ficou disponível após o usuário aceitar a tolerância descrita abaixo.
- **690–692 e 697–699.** O portal exibiu mínimo de 12 parcelas pagas quando o cenário tinha oito. Com 12 pagas, a cotação ficou selecionável. Essas observações de mínimo de parcelas e de troco são específicas dos casos testados. O CRM ainda não replica todos esses bloqueios.
- **699.** O título no NewCorban dizia 1,83%, mas o seletor de taxa e a simulação retornaram **1,80%**. O CRM usa 1,80%.
- **685.** O código não constava na lista comercial de 30/11. As tabelas antigas fora dessa lista não entram no cálculo por código.

## Regressões e casos fictícios

### Cotações adicionais de 30/11

| Mudança em relação ao cenário-base da seção anterior | NewCorban por código |
|---|---|
| Saldo maior, nova parcela de R$ 600,00 | 680 = R$ 722,34, 681 = R$ 929,80, 682 = R$ 1.245,89, 683 = R$ 1.459,93 |
| Saldo menor, oito parcelas pagas | 690 = R$ 555,50, 691 = R$ 597,95, 692 = R$ 662,60, 697 = R$ 262,65, 698 = R$ 305,88, 699 = R$ 371,73 |
| Contrato independente da tabela 688, saldo fixo de R$ 48.075,37, parcela atual e nova de R$ 1.020,61, 96 parcelas e 12 pagas | R$ 616,32, ante R$ 616,31 no CRM |
| Saldo maior, saldo-base de R$ 23.475,44, taxa original de 1,99% se recalculado | 677 = R$ 2.247,56, 687 = R$ 3.265,46, 688 = R$ 3.476,66, 689 = R$ 3.690,50, 694 = R$ 1.964,25, 695 = R$ 2.179,70, 696 = R$ 2.397,91. O teto bloqueou selecionar a proposta. |

A matriz principal automatizada tem 34 pontos, distribuídos entre 24 tabelas do catálogo, quatro cotações com nova parcela de R$ 600 e seis cotações com oito pagas na faixa menor. Desses, 24 coincidiram exatamente e dez ficaram a R$ 0,01 do NewCorban. O teste independente de 688 e a rodada com saldo de R$ 23.475,44 ficam em regressões próprias.

### Controles históricos de cálculo

| Caso | Entradas de referência | Resultado esperado no CRM |
|---|---|---|
| 675, PAN em 03/11/2026 | Parcela R$ 400,00, saldo de entrada R$ 16.111,00, 96 parcelas, 12 pagas, taxa original 1,85% e saldo automático. Dia do benefício 3. | Saldo-base R$ 16.985,43, coeficiente 0,02205492, bruto R$ 18.136,54 e troco R$ 1.092,61. |
| 675, teste acima do teto em 05/11/2026 | Parcela atual e nova de R$ 531,30, saldo fixo R$ 19.283,83, 96 parcelas e 12 pagas. Liberação 05/11, ambos os primeiros vencimentos em 05/01/2027. | Bruto R$ 24.060,44, troco R$ 4.615,93 e taxa efetiva de aproximadamente 2,2598%. A prévia aparece e a proposta fica bloqueada. |

### Contratos fictícios conferidos no CRM isolado

Foram executadas 48 prévias do motor, duas para cada tabela, com números fictícios e sem gravar proposta. Use 30/11/2026, 96 parcelas originais, 12 pagas, taxa atual informada de 1,75%, saldo fixo e desconto automático. A tabela abaixo dá um resultado reproduzível de cada conjunto de entradas. São **resultados esperados do CRM**. O portal não devolveu uma cotação nova para esses contratos fictícios.

| Tabela | Saldo-base | Parcela atual | Nova parcela | Coeficiente CRM | Bruto CRM | Troco CRM |
|---|---:|---:|---:|---:|---:|---:|
| 690 | R$ 4.000,00 | R$ 92,00 | R$ 160,00 | 0,02238655 | R$ 7.147,15 | R$ 3.034,45 |
| 697 | R$ 5.000,00 | R$ 115,00 | R$ 180,00 | 0,02367136 | R$ 7.604,12 | R$ 2.508,10 |
| 677 | R$ 16.000,00 | R$ 368,00 | R$ 550,00 | 0,02195081 | R$ 25.056,02 | R$ 8.724,35 |
| 688 | R$ 20.000,00 | R$ 460,00 | R$ 630,00 | 0,02092122 | R$ 30.112,97 | R$ 9.739,24 |

<details>
<summary>Trocos esperados nas 48 prévias fictícias do CRM</summary>

Use as entradas a seguir para reproduzir os dois cenários de cada faixa. Os seis códigos de 690–692 e 697–699 usam saldo menor. Os demais usam saldo maior.

| Faixa | Cenário | Saldo-base | Parcela atual | Nova parcela |
|---|---|---:|---:|---:|
| Menor | Primeiro | R$ 4.000,00 | R$ 92,00 | R$ 160,00 |
| Menor | Segundo | R$ 5.000,00 | R$ 115,00 | R$ 180,00 |
| Maior | Primeiro | R$ 16.000,00 | R$ 368,00 | R$ 550,00 |
| Maior | Segundo | R$ 20.000,00 | R$ 460,00 | R$ 630,00 |

| Código | Primeiro cenário da faixa | Segundo cenário da faixa |
|---:|---:|---:|
| 675 | R$ 8.253,12 | R$ 7.834,53 |
| 676 | R$ 8.439,94 | R$ 8.048,52 |
| 677 | R$ 8.724,35 | R$ 8.374,31 |
| 678 | R$ 8.916,94 | R$ 8.594,90 |
| 679 | R$ 9.210,22 | R$ 8.930,85 |
| 680 | R$ 6.964,60 | R$ 6.358,60 |
| 681 | R$ 7.154,80 | R$ 6.576,46 |
| 682 | R$ 7.444,55 | R$ 6.908,35 |
| 683 | R$ 7.640,74 | R$ 7.133,08 |
| 684 | R$ 7.949,34 | R$ 7.484,73 |
| 686 | R$ 9.508,98 | R$ 9.273,05 |
| 687 | R$ 9.711,24 | R$ 9.504,73 |
| 688 | R$ 9.915,97 | R$ 9.739,24 |
| 689 | R$ 10.123,32 | R$ 9.976,74 |
| 690 | R$ 3.034,45 | R$ 2.929,80 |
| 691 | R$ 3.088,80 | R$ 2.990,93 |
| 692 | R$ 3.171,55 | R$ 3.084,03 |
| 693 | R$ 8.253,91 | R$ 7.833,59 |
| 694 | R$ 8.460,10 | R$ 8.069,79 |
| 695 | R$ 8.668,94 | R$ 8.309,01 |
| 696 | R$ 8.880,49 | R$ 8.551,32 |
| 697 | R$ 2.659,61 | R$ 2.508,10 |
| 698 | R$ 2.714,95 | R$ 2.570,35 |
| 699 | R$ 2.799,23 | R$ 2.665,17 |

</details>

Para um teste controlado no portal que tenha resposta, varie primeiro a nova parcela com o contrato fixo. Depois use outro saldo dentro da mesma faixa. Se quiser manter aproximadamente a taxa efetiva, conserve também a razão entre a parcela atual e o saldo, o prazo restante e as datas. Reserve uma cotação de outro cenário para verificar o resultado após o ajuste.

## Hipóteses e caminhos que já foram investigados

| Hipótese | Resultado da investigação |
|---|---|
| Alterar primeiro o coeficiente para eliminar R$ 300–450 de diferença | Alinhar as datas explicou a maior parte. Em 30/11, algumas prévias com o calendário anterior divergiram em até R$ 456,29. Com as datas inferidas, a matriz final ficou a no máximo R$ 0,01. |
| Toda tabela de carência usa a mesma liberação | D+5 para todo o grupo deixou erros de até R$ 1,99 em 680–683 e R$ 0,73 na faixa de 697–699. D+3 aproximou esses dois grupos. D+5 reproduziu as referências de 684 e 693–696. A distinção é inferida e datada. |
| Trocar a ordem de arredondamento resolve o centavo de 688 | Com o fator vigente, arredondar só no fim também produz R$ 616,31. Com os arredondamentos intermediários atuais, os intervalos de fator compatíveis com as duas primeiras cotações e com o terceiro caso são disjuntos. Ajustar um fator só para fechar o centavo não estabelece a regra do banco. |
| O fator 0,96627 representa diretamente IOF | Há uma coincidência numérica com um cálculo tributário investigado. O portal mostrou IOF de R$ 0,00 nas cotações utilizadas. A decomposição de encargos ficou sem confirmação. |
| Usar taxa do refinanciamento como fallback da taxa original | Na falta da taxa original, o saldo mudava ao trocar de tabela, apesar de ser o mesmo contrato. O CRM passou a conservar o saldo informado. |
| O troco líquido sozinho revela coeficiente e descontos | Com saldo e calendário fixos, variar a nova parcela mede o efeito combinado de coeficiente e descontos na saída. Para separá-los, obtenha um valor bruto ou coeficiente bancário, o saldo atualizado e os encargos, ou uma referência de etapas equivalente. |

## Roteiro de manutenção

### Atualizar comissões e catálogo

1. Faça a rotina de Git do `AGENTS.md`. Use a planilha fornecida como evidência comercial. Registre a data, o convênio, a modalidade e a financeira. Para a lista de 30/11, o recorte foi `INSS`, `REFIN DA PORT` e `QUALIBANKING`.
2. Extraia o **código Quali no nome comercial**, a taxa, o prazo, a carência e a faixa. Em `000680`, por exemplo, o código usado no simulador é `680`. O campo `CODIGO` da planilha pode usar outro identificador. Na lista usada, `COMISSAO_TOTAL` e `COMISSAO_VISTA` coincidiam nas 24 linhas. Se divergirem em uma nova lista, confirme qual percentual se aplica. As colunas de taxa dessa planilha vieram zeradas. A taxa comercial foi lida no nome e conferida no seletor efetivo do portal quando houve conflito.
3. Compare por código. Atualize `INSS_PORT_REFIN_TABELAS` e a disponibilidade em `INSS_PORT_REFIN_TABELAS_ATIVAS` conforme as tabelas vigentes e conferidas. Preserve as referências históricas com sua proveniência. Uma alteração isolada de comissão não fornece evidência para trocar coeficientes, calendário ou descontos.
4. Atualize as regressões correspondentes. Confira taxa efetiva, carência, limites inclusivos de saldo, comissão e códigos retirados. Registre fonte e data, mantendo dados de clientes e documentos operacionais fora do Git.

### Comparar com o NewCorban

1. Comece pelo **mês de referência**. Reproduza o contrato com mesmos saldo-base, parcela atual, taxa original, prazo, parcelas pagas, nova parcela, tabela, carência e opção de seguro. Compare base, liberação e primeiros vencimentos antes de investigar o coeficiente.
2. Faça um caso para cada faixa de saldo relevante, com e sem carência. Use uma tabela conhecida como controle. Se precisar de contratos fictícios, rode no CRM com SQLite e anexos temporários. No NewCorban, use apenas a simulação de uma aba separada, sem proposta em andamento, preservando o cadastro e o rascunho usados pelo operador.
3. Se aparecer **“Aguardando simulação”**, confira a seleção do convênio, banco de origem, tabela, prazo e contrato incluído. Repita a cotação do controle com os mesmos números depois de conferir esses campos. Se persistir, use uma aba com cotação funcional. O problema também ocorreu ao operador e a causa técnica ficou em aberto.
4. Registre código, taxa efetiva selecionada, prazo, carência, parcela, saldo-base, datas, troco, aviso do portal e condição de seleção. Quando disponíveis, guarde em registro anonimizado o valor bruto ou coeficiente, saldo efetivamente usado na quitação e encargos discriminados. O botão de impressão não disponibilizou esses intermediários nas sessões consultadas.
5. Compare com a tolerância acordada. Rode um cenário com outra parcela e outro saldo para testar o ajuste fora da amostra. Se a fonte exibir só o líquido, identifique como inferidos os estágios reconstruídos. Comprove calendário e valores para outra data antes de generalizar uma regra mensal.
6. Valide no navegador a prévia e o botão Calcular, os dois grupos do filtro, cálculo livre, datas explícitas, entrada manual, PDF, Corban e a seleção de dois contratos com campos ausentes no segundo. Para gravação individual e lote, use SQLite isolado e confira integridade e chaves estrangeiras.
7. Execute os comandos do AGENTS. Informe o maior desvio, a data-base, as tabelas afetadas, os casos que ainda dependem do banco e se a instância em uso carregou o novo código. Commit e push seguem a autorização do usuário.

## Tolerâncias e limites

- O usuário aceitou diferença de **até R$ 20** em trocos de cenários comparáveis, incluindo a diferença de R$ 0,01 da 688. Use a tolerância como critério de conferência. Diferenças de centenas de reais exigem investigação, começando pelo calendário.
- A matriz de 30/11 verifica a paridade dos trocos **naqueles cenários**. É preciso nova conferência para demonstrar essa tolerância em outro ciclo, outra política bancária, outra combinação de encargos ou uma operação com seguro.
- As regras de arredondamento do CRM foram testadas. Para confirmar a ordem bancária, procure demonstrativo com datas efetivas, bruto ou coeficiente com precisão, saldo na data de liberação, encargos e como cada estágio é arredondado.
- O NewCorban disponibiliza uma API oficial de simulação, com token, permissão de simulação e envio de dados do cliente. Ela é uma fonte potencial mediante acesso e autorização específicos. [Documentação oficial da simulação Qualibank](https://developers.newcorban.com.br/referencia/simulate-portability-refin-qualibank)
- A Quali descreve o uso de coeficientes bancários no seu simulador de parceiros. O artigo público não especifica o calendário, os fatores líquidos ou os encargos de cada tabela do NewCorban. [Simulador de Portabilidade INSS da Quali](https://qualibanking.com.br/blog/simulador-de-portabilidade-inss-da-quali-simule-compare-e-feche-mais.html)
