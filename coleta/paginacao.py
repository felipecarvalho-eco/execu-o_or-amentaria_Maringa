"""Leitura de listas paginadas do portal, com várias páginas baixadas ao mesmo tempo.

Desde dezembro de 2026 o portal devolve no máximo 100 registros por página, mesmo quando se pede
2000. A lista de empenhos da Prefeitura passou de 25 para cerca de 500 páginas, e baixá-las uma a
uma levava mais de 10 minutos por ano. Aqui a primeira página diz quantas são, e as demais são
baixadas em paralelo (poucas ao mesmo tempo, para não sobrecarregar o portal).

O tamanho pedido é sempre 100. Com um tamanho maior, /api/diarias devolve só os 100 primeiros
registros e diz que o total é 100 (em 08/12/2026 o painel ficou com 600 diárias em vez de ~3.200).

A ordenação explícita (sort=id,asc) importa: sem ela, as páginas depois da primeira de uma lista
filtrada (por exemplo, empenhos de um órgão) levam uns 30 segundos cada; com ela, menos de 2. Ela
também garante que a mesma consulta devolva as páginas sempre na mesma ordem.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

TRABALHADORES = 6


def todas(get, path: str, ano: int, params: dict, entidade: int, tamanho: int = 100,
          trabalhadores: int = TRABALHADORES) -> tuple[list[dict], dict]:
    """(registros de todas as páginas, em ordem; resposta da primeira página)."""
    def pagina(n: int) -> dict:
        return get(path, ano, {"sort": "id,asc", **params, "page": n, "size": tamanho}, entidade=entidade)

    primeira = pagina(0)
    total = primeira.get("totalPages", 0) or 0
    respostas = [primeira]
    if total > 1:
        with ThreadPoolExecutor(max_workers=trabalhadores) as ex:
            respostas += list(ex.map(pagina, range(1, total)))
    registros = [x for r in respostas for x in (r.get("content") or [])]
    return registros, primeira
