#!/usr/bin/env python3
"""Coleta da execução orçamentária da Prefeitura de Maringá-PR.

Fonte: Portal da Transparência (sistema Elotech Oxy)
  https://transparencia.maringa.pr.gov.br/portaltransparencia/1/
  API pública usada pelo próprio portal:
  https://maringa.oxy.elotech.com.br/portaltransparencia-api

Uso:
  python coleta/coletar.py --saida painel/dados
  python coleta/coletar.py --saida painel/dados --anos 2024 2025 2026
  python coleta/coletar.py --saida painel/dados --sem-credores

Gera em --saida (todos escritos de forma atômica; nada é sobrescrito se a
coleta falhar):
  despesas.csv     despesa por mês x órgão/unidade/função/subfunção/programa/
                   ação/categoria/grupo/modalidade/elemento/fonte
  receitas.csv     receita por mês x natureza da receita
  credores.csv     empenhos agregados por credor e mês de emissão
  repasses.csv     repasses da Prefeitura a cada entidade, por mês (previsto x recebido)
  empenhos.csv     lista de empenhos, um por linha (só com --com-empenhos)
  execucao.json    objeto lido pelo painel (meta + despesas agregadas + receitas)
  execucao.js      o mesmo objeto como `window.DADOS_EXECUCAO = {...};`
  credores.json    meta + credores (separado para não pesar o painel)
  credores.js      o mesmo objeto como `window.DADOS_CREDORES = {...};`
  atas.js/.json    atas de registro de preços vigentes, com os itens (aba Atas vigentes)
  atas.csv         um item de ata por linha
  ipplam.js/.json  orçamento do IPPLAM mês a mês (3 anos), com empenhos, contratos e pagamentos (aba IPPLAM)

O esquema está documentado em coleta/ESQUEMA.md.
Sai com código != 0 em qualquer falha ou se a validação dos totais não bater.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sbmg  # noqa: E402  (balancetes do aeroporto)
import paginacao  # noqa: E402  (listas paginadas, várias páginas ao mesmo tempo)
import compras_viagens as cv  # noqa: E402  (licitações, diárias e passagens)
import gastos as gs  # noqa: E402  (cada empenho com secretaria, elemento e licitação)
import repasses as rp  # noqa: E402  (repasses da Prefeitura às outras entidades)
import prestacao as pc  # noqa: E402  (data da prestação de contas das diárias, lida dos PDFs)
import atas as at  # noqa: E402  (atas de registro de preços vigentes, com os itens)
import ipplam as ip  # noqa: E402  (orçamento do IPPLAM mês a mês, empenhos, contratos e pagamentos)

# A mesma API é servida em dois endereços oficiais: o domínio da Prefeitura e o do fornecedor (Elotech).
# A coleta usa o primeiro que responder. PORTAL_API (variável de ambiente) força um endereço.
ENDERECOS_API = [u for u in [os.environ.get("PORTAL_API", "").rstrip("/")] if u] or [
    "https://transparencia.maringa.pr.gov.br/portaltransparencia-api",
    "https://maringa.oxy.elotech.com.br/portaltransparencia-api",
]
API = ENDERECOS_API[0]
PORTAL = "https://transparencia.maringa.pr.gov.br/portaltransparencia/1/"
ENTIDADE_PRINCIPAL = 1  # PREFEITURA DO MUNICIPIO DE MARINGA
ENTIDADE = ENTIDADE_PRINCIPAL  # entidade sendo coletada no momento (alterada no laço de main)
# Nomes curtos para o painel; entidades novas no portal usam o nome oficial.
NOMES_CURTOS = {
    1: "Prefeitura (administração direta)",
    3: "Maringá Previdência",
    4: "IAM - Instituto Ambiental",
    6: "Câmara Municipal",
    9: "AMR - Agência de Regulação",
    10: "SBMG - Terminais Aéreos",
    15: "IPPLAM - Instituto de Planejamento",
}
# Entidades municipais que não estão no portal Elotech. Os repasses da Prefeitura a elas aparecem
# como credor nos empenhos; o script resume esses valores em meta.fora_do_portal.
FORA_DO_PORTAL = [
    {"nome": "INPACTA - Instituto de Projetos Avançados", "tipo": "Serviço social autônomo",
     "cnpj": "63.783.232/0001-83", "transparencia": "https://inpacta.org.br/transparencia",
     "observacao": "Publica só documentos em PDF (contratos de gestão, atas, prestações de contas), sem "
                   "dados de execução. Os valores abaixo são o que a Prefeitura empenhou/pagou ao INPACTA."},
]
TIPOS = {"E": "Executivo", "L": "Legislativo", "R": "Previdência (RPPS)", "A": "Administração indireta"}
NAO_INF = "Não informado"
TOL = 0.05  # diferença em reais aceita sem aviso nas validações
TOL_REL = 1e-4  # diferença relativa máxima (0,01%) aceita com aviso; acima disso a coleta falha
AVISOS: list[str] = []


def conferir(rotulo: str, folhas: float, total: float) -> None:
    """O portal às vezes tem nós-pai que não batem com a soma dos filhos por centavos/reais.
    Diferenças pequenas viram aviso (registrado em meta.avisos); grandes interrompem a coleta."""
    dif = abs(folhas - total)
    if dif <= TOL:
        return
    msg = f"{rotulo}: soma das folhas ({folhas:.2f}) difere do total do portal ({total:.2f}) em {dif:.2f}"
    if dif > TOL_REL * max(abs(total), 1.0):
        raise RuntimeError(msg)
    log("  aviso: " + msg)
    AVISOS.append(msg)

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "coleta-execucao-orcamentaria/1.0", "Accept": "application/json"})


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def get(path: str, exercicio: int, params: dict | None = None, tentativas: int = 5, timeout: int = 180,
        entidade: int | None = None, binario: bool = False):
    """GET na API com cabeçalhos entidade/exercicio e novas tentativas com espera crescente."""
    headers = {"entidade": str(entidade or ENTIDADE), "exercicio": str(exercicio)}
    erro = None
    for i in range(tentativas):
        try:
            r = SESSION.get(API + path, params=params or {}, headers=headers, timeout=timeout)
            if r.status_code == 200:
                return r.content if binario else r.json()
            erro = f"HTTP {r.status_code}: {r.text[:300]}"
        except (requests.RequestException, ValueError) as e:
            erro = repr(e)
        espera = 5 * 2 ** i
        log(f"  falha em {path} ({erro}); nova tentativa em {espera}s")
        time.sleep(espera)
    raise RuntimeError(f"Falha definitiva em {path} {params}: {erro}")


def escolher_api() -> None:
    """Testa os endereços da API e fica com o primeiro que responde."""
    global API
    falhas = []
    for url in ENDERECOS_API:
        try:
            r = SESSION.get(url + "/api/entidades/lista", params={"fields": "id,nome"},
                            headers={"entidade": "1", "exercicio": str(dt.date.today().year)}, timeout=60)
            if r.status_code == 200 and isinstance(r.json(), list):
                API = url
                log(f"API: {url}")
                return
            falhas.append(f"{url}: HTTP {r.status_code}")
        except (requests.RequestException, ValueError) as e:
            falhas.append(f"{url}: {e!r}")
    raise RuntimeError("Nenhum endereço da API respondeu: " + " | ".join(falhas))


def fim_do_mes(ano: int, mes: int) -> dt.date:
    prox = dt.date(ano + (mes == 12), mes % 12 + 1, 1)
    return prox - dt.timedelta(days=1)


def meses_do_ano(ano: int, hoje: dt.date) -> list[int]:
    if ano < hoje.year:
        return list(range(1, 13))
    if ano == hoje.year:
        return list(range(1, hoje.month + 1))
    return []


def num(v) -> float:
    return float(v or 0)


def r2(v: float) -> float:
    v = round(v, 2)
    return 0.0 if v == 0 else v


# --------------------------------------------------------------------------- despesas
# A API devolve uma árvore; cada nó tem `programatica` com segmentos separados por ponto:
# órgão . unidade . função . subfunção . programa . ação . categoria . grupo . modalidade . elemento . fonte
SEG_DESPESA = ["orgao", "unidade", "funcao", "subfuncao", "programa", "acao",
               "categoria", "grupo", "modalidade", "elemento", "fonte_recurso"]


def despesa_acumulada(ano: int, mes: int) -> dict:
    """Despesa de 01/jan até o fim de `mes` (valores acumulados no ano) por folha."""
    dados = get("/despesapornivel/detalhada", ano, {
        "entidade": ENTIDADE, "exercicio": ano, "execucao": "true",
        "dataInicial": f"{ano}-01-01", "dataFinal": fim_do_mes(ano, mes).isoformat()})
    if not isinstance(dados, list):
        raise RuntimeError(f"Despesa {ano}-{mes:02d}: resposta inesperada")
    if not dados and ENTIDADE == ENTIDADE_PRINCIPAL:
        raise RuntimeError(f"Despesa {ano}-{mes:02d}: resposta vazia")
    desc = {x["programatica"]: (x.get("descricao") or "").strip() for x in dados}
    folhas = {}
    for x in dados:
        cod = x["programatica"]
        segs = cod.split(".")
        if x.get("aceitaMovimentacao") != "S":
            continue
        if len(segs) != len(SEG_DESPESA):
            raise RuntimeError(f"Programática inesperada: {cod}")
        folhas[cod] = {
            "dotacao_inicial": num(x["valorPrevisto"]),
            "dotacao_atualizada": num(x["valorAtualizado"]),
            "empenhado": num(x["valorEmpenhado"]),
            "liquidado": num(x["valorLiquidado"]),
            "pago": num(x["valorPago"]),
        }
    # validação: soma das folhas == soma dos órgãos
    for k, campo in [("empenhado", "valorEmpenhado"), ("pago", "valorPago"), ("dotacao_atualizada", "valorAtualizado")]:
        a = sum(f[k] for f in folhas.values())
        b = sum(num(x[campo]) for x in dados if x["nivel"] == 1)
        conferir(f"Despesa {ano}-{mes:02d} {k}", a, b)
    return {"folhas": folhas, "desc": desc}


def coletar_despesas(ano: int, meses: list[int]) -> list[dict]:
    linhas = []
    anterior = {}
    descricoes = {}
    for mes in meses:
        log(f"Despesas {ENTIDADE}/{ano}-{mes:02d}")
        acum = despesa_acumulada(ano, mes)
        descricoes.update(acum["desc"])
        for cod, f in acum["folhas"].items():
            p = anterior.get(cod, {})
            mov = {k: f[k] - p.get(k, 0.0) for k in ("empenhado", "liquidado", "pago")}
            mudou_dotacao = abs(f["dotacao_atualizada"] - p.get("dotacao_atualizada", 0.0)) > 0.004
            if mes == meses[0] or mudou_dotacao or any(abs(v) > 0.004 for v in mov.values()):
                linhas.append({"cod": cod, "ano": ano, "mes": mes,
                               "dotacao_inicial": f["dotacao_inicial"],
                               "dotacao_atualizada": f["dotacao_atualizada"], **mov})
        # folhas que sumiram (raro): zera a posição
        for cod in set(anterior) - set(acum["folhas"]):
            p = anterior[cod]
            linhas.append({"cod": cod, "ano": ano, "mes": mes, "dotacao_inicial": p["dotacao_inicial"],
                           "dotacao_atualizada": 0.0,
                           **{k: -p[k] for k in ("empenhado", "liquidado", "pago")}})
        anterior = acum["folhas"]

    saida = []
    for l in linhas:
        segs = l["cod"].split(".")
        reg = {"ano": l["ano"], "mes": l["mes"]}
        for i, nome in enumerate(SEG_DESPESA):
            prefixo = ".".join(segs[: i + 1])
            reg[nome + "_codigo"] = codigo_despesa(nome, segs, i)
            reg[nome] = descricoes.get(prefixo) or NAO_INF
        # modalidade de aplicação (9º segmento): 91 = intraorçamentária (pagamento a outra entidade do município)
        reg["modalidade_aplicacao"] = f"{segs[8]} - {reg['modalidade']}"
        reg["programatica"] = l["cod"]
        for k in ("dotacao_inicial", "dotacao_atualizada", "empenhado", "liquidado", "pago"):
            reg[k] = r2(l[k])
        saida.append(reg)
    return saida


def codigo_despesa(nome: str, segs: list[str], i: int) -> str:
    if nome == "unidade":
        return ".".join(segs[:2])
    if nome in ("grupo", "modalidade", "elemento"):  # natureza da despesa: 3.1.90.07
        return ".".join(segs[6: i + 1])
    return segs[i]


# --------------------------------------------------------------------------- receitas
def receita_acumulada(ano: int, mes: int) -> dict:
    dados = get("/api/receitas/detalhada", ano, {
        "entidade": ENTIDADE, "exercicio": ano,
        "dataInicial": f"{ano}-01-01", "dataFinal": fim_do_mes(ano, mes).isoformat()})
    if not isinstance(dados, list):
        raise RuntimeError(f"Receita {ano}-{mes:02d}: resposta inesperada")
    if not dados and ENTIDADE == ENTIDADE_PRINCIPAL:
        raise RuntimeError(f"Receita {ano}-{mes:02d}: resposta vazia")
    codigos = [x["receita"] for x in dados]
    desc = {x["receita"]: (x.get("descricao") or "").strip() for x in dados}
    nivel = {x["receita"]: x["nivel"] for x in dados}
    folhas = defaultdict(lambda: defaultdict(float))
    conj = set(codigos)
    for x in dados:
        c = x["receita"]
        # folha = nó sem filhos (a árvore usa prefixos de código)
        if any(o != c and o.startswith(c) for o in conj if len(o) > len(c)):
            continue
        f = folhas[c]
        f["previsto_inicial"] += num(x["valorOrcado"]) + num(x["valorDeducaoInicial"])
        f["previsto"] += num(x["valorOrcadoAtualizado"])
        f["arrecadado_bruto"] += num(x["valorArrecadado"])
        f["deducoes"] += num(x["valorDeducao"])
        f["arrecadado"] += num(x["valorRealizadoLiquido"])
    a = sum(f["arrecadado_bruto"] for f in folhas.values())
    b = sum(num(x["valorArrecadado"]) for x in dados if x["nivel"] == 1)
    conferir(f"Receita {ano}-{mes:02d} arrecadado_bruto", a, b)
    return {"folhas": folhas, "desc": desc, "nivel": nivel}


def coletar_receitas(ano: int, meses: list[int]) -> list[dict]:
    linhas, anterior, desc, nivel = [], {}, {}, {}
    fluxos = ("arrecadado_bruto", "deducoes", "arrecadado")
    for mes in meses:
        log(f"Receitas {ENTIDADE}/{ano}-{mes:02d}")
        acum = receita_acumulada(ano, mes)
        desc.update(acum["desc"]); nivel.update(acum["nivel"])
        for c, f in acum["folhas"].items():
            p = anterior.get(c, {})
            mov = {k: f[k] - p.get(k, 0.0) for k in fluxos}
            if mes == meses[0] or abs(f["previsto"] - p.get("previsto", 0.0)) > 0.004 or any(abs(v) > 0.004 for v in mov.values()):
                linhas.append({"codigo": c, "ano": ano, "mes": mes, "previsto_inicial": f["previsto_inicial"],
                               "previsto": f["previsto"], **mov})
        anterior = {c: dict(f) for c, f in acum["folhas"].items()}

    # ancestrais por prefixo, ordenados por nível
    todos = sorted(desc, key=lambda c: (nivel.get(c, 99), c))
    saida = []
    for l in linhas:
        c = l["codigo"]
        anc = sorted((o for o in todos if c.startswith(o)), key=lambda o: nivel.get(o, 99))
        nomes = [desc[o] for o in anc]
        reg = {
            "ano": l["ano"], "mes": l["mes"],
            "categoria": nomes[0] if len(nomes) > 0 else NAO_INF,
            "origem": nomes[1] if len(nomes) > 1 else NAO_INF,
            "especie": nomes[2] if len(nomes) > 2 else NAO_INF,
            "rubrica": nomes[-1] if nomes else NAO_INF,
            "natureza_codigo": c,
            # categorias 7 e 8 = receitas correntes/de capital intraorçamentárias (vindas de outra entidade do município)
            "intra_orcamentaria": c[:1] in ("7", "8"),
            "fonte_recurso": NAO_INF,
        }
        for k in ("previsto_inicial", "previsto", "arrecadado_bruto", "deducoes", "arrecadado"):
            reg[k] = r2(l[k])
        saida.append(reg)
    return saida


# --------------------------------------------------------------------------- empenhos / credores
def coletar_empenhos(ano: int, ate: dt.date) -> list[dict]:
    busca = (f"id.exercicio=='{ano}' and id.entidade=='{ENTIDADE}' and "
             f"data>='{ano}-01-01' and data<='{ate.isoformat()}'")
    registros, d = paginacao.todas(get, "/empenhos/lista", ano, {"search": busca, "entidade": ENTIDADE}, ENTIDADE)
    log(f"Empenhos {ENTIDADE}/{ano}: {d['totalElements']} registros")
    esperado = d["totalElements"]
    saida = []
    for e in registros:
        nome = (e.get("nome") or "").strip()
        doc, _, razao = nome.partition(" - ")
        if not razao:
            doc, razao = "", nome
        saida.append({
            "ano": ano, "empenho": e.get("empenhoExercicio"), "data": e.get("data"),
            "mes": int(str(e.get("data"))[5:7]),
            "credor_documento": doc.strip(), "credor": razao.strip() or NAO_INF,
            "fonte_recurso": e.get("fonteRecurso") or NAO_INF,
            "historico": (e.get("historico") or "").replace("\r", " ").replace("\n", " ").strip(),
            "empenhado": r2(num(e.get("valorEmpenhado"))), "anulado": r2(num(e.get("valorAnulado"))),
            "liquidado": r2(num(e.get("valorLiquidado"))), "pago": r2(num(e.get("valorPago"))),
            "a_pagar": r2(num(e.get("valorAPagar"))),
        })
    if len(saida) != esperado:
        raise RuntimeError(f"Empenhos {ENTIDADE}/{ano}: recebidos {len(saida)} de {esperado}")
    return saida


def agregar_credores(empenhos: list[dict]) -> list[dict]:
    ag = defaultdict(lambda: {"qtd_empenhos": 0, "empenhado": 0.0, "anulado": 0.0, "liquidado": 0.0, "pago": 0.0})
    for e in empenhos:
        k = (e["entidade"], e["ano"], e["mes"], e["credor_documento"], e["credor"])
        a = ag[k]
        a["qtd_empenhos"] += 1
        for c in ("empenhado", "anulado", "liquidado", "pago"):
            a[c] += e[c]
    return [{"entidade": k[0], "ano": k[1], "mes": k[2], "credor_documento": k[3], "credor": k[4],
             "qtd_empenhos": v["qtd_empenhos"],
             **{c: r2(v[c]) for c in ("empenhado", "anulado", "liquidado", "pago")}}
            for k, v in sorted(ag.items())]


# --------------------------------------------------------------------------- objeto do painel
def agregar_painel(linhas_folha: list[dict], id_folha: str, dims: list[str],
                   posicoes: list[str], fluxos: list[str]) -> list[dict]:
    """Agrega linhas de folha nas dimensões do painel.

    Fluxos (movimento do mês) são somados. Posições (dotação/previsão) são recompostas com a
    última posição conhecida de cada folha, para que a linha do mês traga o saldo correto do grupo
    (o painel usa a linha do último mês de cada combinação de dimensões)."""
    por_ano = defaultdict(list)
    for d in linhas_folha:
        por_ano[d["ano"]].append(d)
    saida = []
    for ano in sorted(por_ano):
        linhas = sorted(por_ano[ano], key=lambda d: d["mes"])
        chave_folha, folhas_da_chave = {}, defaultdict(set)
        for d in linhas:
            k = tuple(d[c] for c in dims)
            chave_folha[d[id_folha]] = k
            folhas_da_chave[k].add(d[id_folha])
        posicao = {}
        for mes in sorted({d["mes"] for d in linhas}):
            fluxo = defaultdict(lambda: defaultdict(float))
            for d in (x for x in linhas if x["mes"] == mes):
                posicao[d[id_folha]] = {c: d[c] for c in posicoes}
                f = fluxo[chave_folha[d[id_folha]]]
                for c in fluxos:
                    f[c] += d[c]
            for k, f in fluxo.items():
                pos = [posicao[c] for c in folhas_da_chave[k] if c in posicao]
                saida.append({"ano": ano, "mes": mes, **dict(zip(dims, k)),
                              **{c: r2(sum(p[c] for p in pos)) for c in posicoes},
                              **{c: r2(f[c]) for c in fluxos}})
    return saida


DIM_DESPESA_PAINEL = ["entidade", "orgao", "funcao", "subfuncao", "programa", "categoria", "grupo", "modalidade_aplicacao",
                      "elemento", "fonte_recurso"]
DIM_RECEITA_PAINEL = ["entidade", "categoria", "origem", "fonte_recurso", "intra_orcamentaria"]


def despesas_painel(despesas: list[dict]) -> list[dict]:
    return agregar_painel(despesas, "id_folha", DIM_DESPESA_PAINEL,
                          ["dotacao_inicial", "dotacao_atualizada"], ["empenhado", "liquidado", "pago"])


def receitas_painel(receitas: list[dict]) -> list[dict]:
    return agregar_painel(receitas, "id_folha", DIM_RECEITA_PAINEL,
                          ["previsto_inicial", "previsto"], ["arrecadado_bruto", "deducoes", "arrecadado"])


# --------------------------------------------------------------------------- saída
def escrever_atomico(destino: Path, conteudo: str) -> None:
    destino.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=destino.parent, prefix="." + destino.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(conteudo)
    os.chmod(tmp, 0o644)  # mkstemp cria com 0600
    os.replace(tmp, destino)


def csv_texto(linhas: list[dict]) -> str:
    buf = io.StringIO()
    if linhas:
        w = csv.DictWriter(buf, fieldnames=list(linhas[0].keys()), lineterminator="\n")
        w.writeheader()
        w.writerows(linhas)
    return buf.getvalue()


def viagens_csv(viagens: list[dict]) -> list[dict]:
    """Mesmas colunas em todas as linhas; a prestação de contas vira colunas próprias."""
    saida = []
    for v in viagens:
        p = v.get("prestacao") or {}
        x = {k: val for k, val in v.items() if k not in ("prestacao", "entidade_id", "id_empenho", "estimativa")}
        x.update({"estimativa": bool(v.get("estimativa")), "prestacao_data": p.get("data") or "",
                  "prestacao_arquivos": p.get("arquivos", "") if v.get("tipo") == "Diária" else "",
                  "prestacao_link": p.get("link") or ""})
        saida.append(x)
    return saida


def main() -> int:
    hoje = dt.date.today()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--saida", default="painel/dados", help="pasta de saída (padrão: painel/dados)")
    ap.add_argument("--anos", type=int, nargs="+", default=[hoje.year - 1, hoje.year],
                    help="exercícios a coletar (padrão: ano anterior e ano atual)")
    ap.add_argument("--entidades", type=int, nargs="+",
                    help="ids das entidades (padrão: todas as do portal; 1 = Prefeitura)")
    ap.add_argument("--desde", type=int, default=2026,
                    help="primeiro ano de licitações, diárias e passagens (padrão: 2026)")
    ap.add_argument("--viagens-desde", type=int, default=None,
                    help="primeiro ano de diárias e passagens (padrão: o primeiro de --anos)")
    ap.add_argument("--sem-compras", action="store_true", help="não coleta licitações, diárias e passagens")
    ap.add_argument("--sem-prestacao", action="store_true",
                    help="não lê os PDFs da prestação de contas das diárias (reaproveita os da coleta anterior)")
    ap.add_argument("--prestacao-max-minutos", type=float, default=20,
                    help="tempo máximo lendo PDFs novos da prestação de contas (0 = sem limite; padrão 20)")
    ap.add_argument("--sem-sbmg", action="store_true", help="não lê os balancetes do aeroporto (SBMG)")
    ap.add_argument("--sem-repasses", action="store_true",
                    help="não coleta os repasses da Prefeitura às outras entidades")
    ap.add_argument("--sem-credores", action="store_true", help="não baixa empenhos/credores")
    ap.add_argument("--sem-gastos", action="store_true",
                    help="não gera gastos.js (cada empenho com secretaria, elemento, licitação e contrato)")
    ap.add_argument("--gastos-max-minutos", type=float, default=30,
                    help="tempo máximo baixando detalhes novos de empenhos (0 = sem limite; padrão 30)")
    ap.add_argument("--com-gastos-csv", action="store_true", help="grava também gastos.csv (~35 MB)")
    ap.add_argument("--gastos-threads", type=int, default=4, help="consultas simultâneas ao detalhe (padrão 4)")
    ap.add_argument("--sem-atas", action="store_true", help="não coleta as atas de registro de preços vigentes")
    ap.add_argument("--sem-ipplam", action="store_true",
                    help="não coleta o orçamento do IPPLAM mês a mês com empenhos e pagamentos (aba IPPLAM)")
    ap.add_argument("--com-empenhos", action="store_true",
                    help="grava também empenhos.csv (um empenho por linha, ~20 MB por ano)")
    args = ap.parse_args()

    saida = Path(args.saida)
    anos = sorted(set(args.anos))
    global ENTIDADE
    escolher_api()
    lista = get("/api/entidades/lista", hoje.year, {"fields": "id,nome,cnpj,tipo"})
    entidades = [e for e in lista if not args.entidades or e["id"] in args.entidades]
    if not any(e["id"] == ENTIDADE_PRINCIPAL for e in entidades) and not args.entidades:
        raise RuntimeError("A Prefeitura não aparece na lista de entidades do portal")
    log("Entidades: " + "; ".join(f"{e['id']} {e['nome']}" for e in entidades))

    despesas, receitas, empenhos, info_ent = [], [], [], []
    for ent in entidades:
        ENTIDADE = ent["id"]
        nome = NOMES_CURTOS.get(ENTIDADE, ent["nome"].title())
        disponiveis = {x["id"]["exercicio"] for x in get(f"/api/exercicios/entidade/{ENTIDADE}", hoje.year, {})}
        cont = [len(despesas), len(receitas), len(empenhos)]
        for ano in anos:
            meses = meses_do_ano(ano, hoje)
            if not meses or ano not in disponiveis:
                if ano not in disponiveis:
                    AVISOS.append(f"{nome}: exercício {ano} não existe no portal")
                continue
            d = coletar_despesas(ano, meses)
            r = coletar_receitas(ano, meses)
            e = [] if args.sem_credores else coletar_empenhos(ano, min(hoje, dt.date(ano, 12, 31)))
            for lst, idf in ((d, "programatica"), (r, "natureza_codigo"), (e, None)):
                for x in lst:
                    if idf:
                        x["id_folha"] = f"{ENTIDADE}:{x[idf]}"
            despesas += [{"entidade": nome, "entidade_id": ENTIDADE, **x} for x in d]
            receitas += [{"entidade": nome, "entidade_id": ENTIDADE, **x} for x in r]
            empenhos += [{"entidade": nome, "entidade_id": ENTIDADE, **x} for x in e]
        n = [len(despesas) - cont[0], len(receitas) - cont[1], len(empenhos) - cont[2]]
        if n[0] == 0 and ENTIDADE != sbmg.ENTIDADE_SBMG:  # SBMG: números vêm dos balancetes (empresas)
            AVISOS.append(f"{nome}: o portal não publica execução orçamentária desta entidade")
        info_ent.append({"id": ENTIDADE, "nome": nome, "nome_oficial": ent["nome"], "cnpj": ent.get("cnpj"),
                         "tipo": TIPOS.get(ent.get("tipo"), ent.get("tipo")),
                         "linhas_despesa": n[0], "linhas_receita": n[1], "empenhos": n[2]})
    ENTIDADE = ENTIDADE_PRINCIPAL

    if not despesas or not receitas:
        raise RuntimeError("Coleta vazia: nada será gravado")

    # ---- repasses da Prefeitura às outras entidades (duodécimo, repasses às autarquias, aportes ao RPPS)
    repasses = []
    if not args.sem_repasses and any(e["id"] == ENTIDADE_PRINCIPAL for e in entidades):
        destinos = {e["id"]: NOMES_CURTOS.get(e["id"], e["nome"].title()) for e in entidades
                    if e["id"] not in (ENTIDADE_PRINCIPAL, sbmg.ENTIDADE_SBMG)}
        try:
            repasses = rp.coletar(lambda path, ex, params, entidade: get(path, ex, params, entidade=entidade, tentativas=3),
                                  {a: meses_do_ano(a, hoje) for a in anos}, destinos, AVISOS, log)
        except RuntimeError as e:
            log(f"  aviso: repasses não coletados ({e})")
            AVISOS.append("Repasses da Prefeitura às outras entidades não puderam ser coletados nesta atualização")

    def ult(path):
        try:
            return get(path, hoje.year, {"entidade": ENTIDADE, "exercicio": hoje.year})
        except Exception:
            return None

    # ---- licitações, diárias e passagens (a partir de --desde, padrão 2026)
    licitacoes, viagens = [], []
    anos_cv = [a for a in anos if a >= args.desde]
    viagens_desde = args.viagens_desde if args.viagens_desde is not None else min(anos)
    anos_via = [a for a in anos if a >= viagens_desde]
    if not args.sem_compras:
        for ent in entidades:
            ENTIDADE = ent["id"]
            nome = NOMES_CURTOS.get(ENTIDADE, ent["nome"].title())
            orgaos = {d["orgao_codigo"]: d["orgao"] for d in despesas if d["entidade_id"] == ENTIDADE}
            for ano in sorted(set(anos_cv) | set(anos_via)):
                log(f"Licitações e viagens {ENTIDADE}/{ano}")
                if ano in anos_cv:
                    log("  licitações")
                    licitacoes += cv.coletar_licitacoes(get, ano, ENTIDADE, nome)
                if ano not in anos_via:
                    continue
                log("  órgão de cada empenho")
                mapa = cv.mapa_orgao_empenhos(get, ano, ENTIDADE, orgaos, AVISOS, nome) if orgaos else {}
                orgao_de = (lambda ex, num, m=mapa, a=ano: m.get(num) if ex == a else None)
                log("  diárias")
                viagens += cv.coletar_diarias(get, ano, ENTIDADE, nome, orgao_de)
                log("  passagens")
                viagens += cv.coletar_passagens(get, ano, ENTIDADE, nome)
                viagens += cv.coletar_passagens_empenhos(get, ano, ENTIDADE, nome, orgao_de)
        ENTIDADE = ENTIDADE_PRINCIPAL
        unicos = {}
        for v in viagens:
            if v["ano"] >= viagens_desde:
                unicos[v["id"]] = v
        viagens = sorted(unicos.values(), key=lambda v: (v["data_saida"] or "", v["id"]))
        # prestação de contas das diárias: reaproveita o que a coleta anterior já leu dos PDFs
        try:
            prev_v = json.loads((saida / "diarias.json").read_text(encoding="utf-8"))
            ant_pc = {v["id"]: v["prestacao"] for v in prev_v.get("diarias") or [] if v.get("prestacao")}
        except (OSError, ValueError):
            prev_v, ant_pc = {}, {}
        # trava de segurança: se a lista de viagens encolher muito de uma semana para outra, é quase
        # certo que o portal mudou algo (como o limite de 100 por página em dez/2026). Falhar aqui
        # faz o workflow publicar só o orçamento, manter as viagens da semana anterior e avisar por e-mail.
        n_ant = len(prev_v.get("diarias") or [])
        if n_ant and len(viagens) < 0.8 * n_ant:
            raise RuntimeError(f"Diárias e passagens caíram de {n_ant} para {len(viagens)}; coleta suspeita")
        pc.completar(lambda path, ex, ent: get(path, ex, entidade=ent, tentativas=3),
                     lambda path: get(path, hoje.year, tentativas=3, binario=True),
                     viagens, ant_pc, API, AVISOS, log,
                     max_minutos=-1 if args.sem_prestacao else args.prestacao_max_minutos, hoje=hoje)
        licitacoes.sort(key=lambda l: (l["publicacao"] or "", l["id"]), reverse=True)
        if not licitacoes:
            raise RuntimeError("Nenhuma licitação coletada")

    credores = agregar_credores(empenhos)
    gastos = None
    if not args.sem_gastos and not args.sem_credores:
        try:
            t = (saida / "gastos.js").read_text(encoding="utf-8")
            prev_g = json.loads(t[t.index("{"): t.rindex("}") + 1])
        except (OSError, ValueError):
            prev_g = None
        gastos = gs.coletar(get, empenhos, despesas, licitacoes, [a for a in anos if a >= args.desde],
                            gs.cache_de(prev_g), AVISOS, log, threads=args.gastos_threads,
                            max_minutos=args.gastos_max_minutos)
    # ---- atas de registro de preços vigentes (o uso no ano vem dos empenhos do gastos.js)
    atas = None
    if not args.sem_atas:
        base_uso = gastos
        if base_uso is None:
            try:
                t = (saida / "gastos.js").read_text(encoding="utf-8")
                base_uso = gs.linhas_de(json.loads(t[t.index("{"): t.rindex("}") + 1]))
            except (OSError, ValueError, KeyError):
                base_uso = None
        try:
            atas = at.coletar(lambda path, ex, params, entidade: get(path, ex, params, entidade=entidade, tentativas=3),
                              {e["id"]: NOMES_CURTOS.get(e["id"], e["nome"].title()) for e in entidades},
                              hoje.year, base_uso, AVISOS, log)
            if not atas:
                raise RuntimeError("nenhuma ata vigente encontrada")
        except RuntimeError as e:
            log(f"  aviso: atas não coletadas ({e})")
            AVISOS.append("Atas de registro de preços não puderam ser atualizadas nesta semana; a aba mostra a lista anterior")
            atas = None
    # ---- orçamento do IPPLAM mês a mês, com empenhos, contratos e pagamentos (aba IPPLAM)
    ipplam = None
    if not args.sem_ipplam:
        try:
            ipplam = ip.coletar(lambda path, ex, params, entidade=None: get(path, ex, params, entidade=entidade, tentativas=3),
                                hoje, AVISOS, log)
        except RuntimeError as e:
            log(f"  aviso: IPPLAM não coletado ({e})")
            AVISOS.append("O orçamento do IPPLAM não pôde ser atualizado nesta semana; a aba IPPLAM mostra a semana anterior")
            ipplam = None
    empresas = [] if args.sem_sbmg else sbmg.coletar(
        lambda path, ex, params, entidade: get(path, ex, params, entidade=entidade),
        lambda path, ex, entidade: get(path, ex, entidade=entidade, binario=True),
        anos, API, AVISOS, log)
    fora = []
    for f in FORA_DO_PORTAL:
        por_ano = defaultdict(lambda: defaultdict(float))
        for e in empenhos:
            if e["credor_documento"] == f["cnpj"]:
                for c in ("empenhado", "anulado", "liquidado", "pago"):
                    por_ano[e["ano"]][c] += e[c]
                por_ano[e["ano"]]["qtd_empenhos"] += 1
        fora.append({**f, "repasses_por_ano": [{"ano": a, **{c: (int(v) if c == "qtd_empenhos" else r2(v)) for c, v in sorted(d.items())}}
                                              for a, d in sorted(por_ano.items())]})
    meta = {
        "municipio": "Maringá-PR",
        "entidades": info_ent,
        "fora_do_portal": fora,
        "empresas_fonte": ("SBMG: balancetes mensais publicados em PDF no portal (Publicações > Balancetes "
                           "Mensais). Valores de resultado são do mês; caixa, ativo, empréstimos e patrimônio "
                           "são a posição no fim do mês. Contabilidade empresarial, não orçamentária."),
        "fonte": PORTAL,
        "api": API,
        "atualizado_em": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "portal_atualizado_despesas": ult("/api/ultimas-atualizacoes/last-update-despesas"),
        "portal_atualizado_receitas": ult("/api/ultimas-atualizacoes/last-update-receitas"),
        "anos": anos,
        "mes_corrente_parcial": f"{hoje.year}-{hoje.month:02d}" if hoje.year in anos else None,
        "observacoes": (
            "Valores em reais. empenhado/liquidado/pago/arrecadado são o movimento do mês (podem ser "
            "negativos por anulações/estornos). dotacao_* e previsto são a posição acumulada no fim do mês. "
            "Receita: arrecadado = líquido de deduções (FUNDEB etc.), comparável a previsto. "
            "Entidades: somar todas pode contar duas vezes operações entre elas (ex.: a contribuição patronal "
            "que a Prefeitura paga à Maringá Previdência é despesa de uma e receita da outra). "
            "Credores: agrupados pelo mês de emissão do empenho; liquidado/pago dos credores são a posição "
            "atual de cada empenho (não do mês). Não inclui restos a pagar de exercícios anteriores."),
        "avisos": AVISOS,
        "repasses_fonte": ("Repasses financeiros (transferências financeiras) da Prefeitura às outras entidades: "
                           "módulo Repasses do portal. previsto = previsão anual da Prefeitura; previsto_mes = "
                           "cronograma do mês (quando publicado); recebido/devolvido = movimento do mês, como "
                           "registrado pela entidade que recebe. Não é receita orçamentária de quem recebe."),
        "linhas_csv": {"despesas": len(despesas), "receitas": len(receitas), "credores": len(credores),
                       "repasses": len(repasses)},
    }

    obj = {"meta": meta, "despesas": despesas_painel(despesas), "receitas": receitas_painel(receitas),
           "empresas": empresas, "repasses": repasses}
    js = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    js_cred = json.dumps({"meta": meta, "credores": credores}, ensure_ascii=False, separators=(",", ":"))

    sem_id = lambda L: [{k: v for k, v in x.items() if k != "id_folha"} for x in L]
    escrever_atomico(saida / "despesas.csv", csv_texto(sem_id(despesas)))
    escrever_atomico(saida / "receitas.csv", csv_texto(sem_id(receitas)))
    if empresas:
        escrever_atomico(saida / "empresas.csv", csv_texto(empresas))
    if repasses:
        escrever_atomico(saida / "repasses.csv", csv_texto(repasses))
    if not args.sem_credores:
        escrever_atomico(saida / "credores.csv", csv_texto(credores))
        if args.com_empenhos:
            escrever_atomico(saida / "empenhos.csv", csv_texto(empenhos))
        escrever_atomico(saida / "credores.json", js_cred)
        escrever_atomico(saida / "credores.js", "window.DADOS_CREDORES = " + js_cred + ";\n")
    if not args.sem_compras:
        anteriores, historico = None, []
        try:
            prev = json.loads((saida / "licitacoes.json").read_text(encoding="utf-8"))
            historico = prev.get("mudancas") or []
            # só compara com uma coleta real (não com dados de exemplo ou de outro formato)
            if not prev.get("meta", {}).get("exemplo") and prev.get("meta", {}).get("api"):
                anteriores = prev.get("licitacoes")
        except (OSError, ValueError):
            pass
        mudancas = cv.calcular_mudancas(licitacoes, anteriores, historico, hoje.isoformat())
        meta_cv = {k: meta[k] for k in ("municipio", "fonte", "api", "atualizado_em", "avisos")}
        lic = {"meta": {**meta_cv, "anos": anos_cv,
                        "observacoes": ("Licitações e contratações diretas (dispensa e inexigibilidade) por ano de "
                                        "abertura do processo. valor_estimado = valor máximo; valor_contratado = "
                                        "total vencido/homologado. secretaria é lida do texto do objeto quando ele "
                                        "cita a secretaria. mudancas compara cada coleta com a anterior."),
                        "resumo_situacao": cv.resumo(licitacoes, "grupo")},
               "licitacoes": licitacoes, "mudancas": mudancas}
        via = {"meta": {**meta_cv, "anos": anos_via,
                        "prestacao_fonte": ("Prestação de contas das diárias: data da primeira assinatura eletrônica "
                                            "(SEI) do relatório de viagem feita no dia do retorno ou depois, lida do "
                                            "PDF publicado no portal (com OCR nos escaneados; sem assinatura, vale a data escrita no relatório). "
                                            "sem_relatorio=true: o portal publicou só outros documentos (requisição, "
                                            "notas fiscais). Não é um registro oficial de entrega. "
                                            "estimativa=true: diária que cobre um período (não uma viagem só)."),
                        "observacoes": ("Diárias: valor líquido (empenhado menos anulações), por data de saída; "
                                        "o órgão vem do empenho que pagou a diária. Passagens de duas formas (campo forma): "
                                        "'Adiantamento ao servidor' (valor adiantado para o servidor comprar a "
                                        "passagem; o portal não informa o órgão) e 'Empresa contratada' (empenhos "
                                        "do elemento 3.3.90.33 a agências de viagem e transportadoras, por data do "
                                        "empenho, valor empenhado menos anulado; sem o nome do viajante)."),
                        "resumo_forma": {f: round(sum(v["valor"] for v in viagens if v["forma"] == f), 2)
                                         for f in sorted({v["forma"] for v in viagens})}},
               "diarias": viagens}
        js_lic = json.dumps(lic, ensure_ascii=False, separators=(",", ":"))
        js_via = json.dumps(via, ensure_ascii=False, separators=(",", ":"))
        escrever_atomico(saida / "licitacoes.json", js_lic)
        escrever_atomico(saida / "licitacoes.js", "window.DADOS_LICITACOES = " + js_lic + ";\n")
        escrever_atomico(saida / "licitacoes.csv", csv_texto(licitacoes))
        escrever_atomico(saida / "diarias.json", js_via)
        escrever_atomico(saida / "diarias.js", "window.DADOS_DIARIAS = " + js_via + ";\n")
        escrever_atomico(saida / "diarias.csv", csv_texto(viagens_csv(viagens)))
    if gastos is not None:
        meta_g = {k: meta[k] for k in ("municipio", "fonte", "api", "atualizado_em", "avisos")}
        gas = {"meta": {**meta_g, "anos": [a for a in anos if a >= args.desde], "versao_cache": gs.VERSAO_CACHE,
                        "formato": ("tabela: linhas[i][j] é o valor da coluna colunas[j]; nas colunas que estão em "
                                    "dicionarios, o valor é o índice na lista dicionarios[coluna]"),
                        "sem_detalhe": sum(1 for g in gastos if not g["detalhe"]),
                        "observacoes": ("Um registro por empenho emitido no ano. valor = empenhado menos anulado; "
                                        "liquidado e pago = posição atual do empenho. Secretaria (orgao), unidade, "
                                        "programa, ação, elemento, desdobramento, modalidade, licitação, processo, "
                                        "contrato e itens vêm do detalhe do empenho no portal. link_licitacao "
                                        "aponta para a licitação quando ela está em licitacoes.js. detalhe=false: "
                                        "detalhe ainda não baixado (completa na próxima coleta). valor = "
                                        "empenhado - anulado.")},
               **gs.tabela(gastos)}
        js_g = json.dumps(gas, ensure_ascii=False, separators=(",", ":"))
        escrever_atomico(saida / "gastos.js", "window.DADOS_GASTOS = " + js_g + ";\n")
        if args.com_gastos_csv:
            escrever_atomico(saida / "gastos.csv", csv_texto(gastos))
    if atas is not None:
        meta_a = {k: meta[k] for k in ("municipio", "fonte", "api", "atualizado_em", "avisos")}
        obj_a = {"meta": {**meta_a, "ano_empenhos": hoje.year, "colunas_itens": at.COLUNAS_ITENS,
                          "observacoes": ("Atas de registro de preços vigentes (módulo Contratos / Atas do portal, "
                                          "Tipo ato = Ata de Registro de Preços). Uma linha por ata e fornecedor. "
                                          "vigencia = fim da vigência já com aditivos. itens: lote, ordem, descrição, "
                                          "unidade, quantidade registrada, valor unitário e valor total. O portal não "
                                          "publica o saldo: empenhado_ano é uma estimativa, a soma dos empenhos do ano "
                                          "(de qualquer entidade) que citam a ata e o mesmo fornecedor. categoria é "
                                          "lida do objeto da ata.")},
                 "atas": atas}
        js_a = json.dumps(obj_a, ensure_ascii=False, separators=(",", ":"))
        escrever_atomico(saida / "atas.json", js_a)
        escrever_atomico(saida / "atas.js", "window.DADOS_ATAS = " + js_a + ";\n")
        escrever_atomico(saida / "atas.csv", csv_texto(at.itens_csv(atas)))
    if ipplam is not None:
        meta_i = {k: meta[k] for k in ("municipio", "fonte", "api", "atualizado_em", "avisos")}
        obj_i = {"meta": {**meta_i, "observacoes": (
            "Orçamento do IPPLAM (entidade 15). anos: {ano: {elemento: [[dotação inicial, dotação atualizada, "
            "empenhado, liquidado, pago] acumulados no fim de cada mês]}}; no ano atual o último mês vai até o dia "
            "da coleta (parcial). empenhos: ano atual, um por empenho, com contrato (ctr) e pagamentos (pg: data, "
            "valor líquido de retenções, nota fiscal). Os valores batem com Consultas > Saldo da Dotação do OXY; o "
            "portal não publica reserva de dotação nem pré-empenho.")}, **ipplam}
        js_i = json.dumps(obj_i, ensure_ascii=False, separators=(",", ":"))
        escrever_atomico(saida / "ipplam.json", js_i)
        escrever_atomico(saida / "ipplam.js", "window.DADOS_IPPLAM = " + js_i + ";\n")
    escrever_atomico(saida / "execucao.json", js)
    escrever_atomico(saida / "execucao.js", "window.DADOS_EXECUCAO = " + js + ";\n")
    log(f"OK: {len(despesas)} linhas de despesa, {len(receitas)} de receita, {len(credores)} de credores -> {saida}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        log(f"ERRO: {e}")
        sys.exit(1)
