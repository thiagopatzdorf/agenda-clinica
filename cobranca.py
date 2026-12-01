"""Cobrança da agenda: preço do dia (com promoção por dias do mês), Pix na chave do negócio e assinatura no cartão.

Nasceu do pedido do Samukka Studio (17/11/2026): preço normal, promoção do dia 25 ao dia 5, Pix direto na
chave do dono (sem gateway, sem taxa) e assinatura mensal cobrada no cartão pela Genesis (Genesis Pagar/Stripe).
Tudo é dado da clínica (colunas `pix_chave`, `promo_dias`, `assinatura`); nada aqui sabe de nicho.

Pix estático não avisa quem pagou: o agendamento nasce `pix_pendente` e o dono marca `pago` no painel quando o
dinheiro cai. A assinatura vale pelo estado que o Genesis Pagar devolve (`acesso`), nunca por palavra do cliente.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import urllib.parse
import urllib.request

import pix
from nucleo import Erro

PAGAMENTOS = ("", "pix_pendente", "pago", "assinatura", "no_local")
CHAVE_PIX = re.compile(r"^(\+55\d{10,11}|\d{11}|\d{14}|[^@\s]+@[^@\s]+\.[^@\s]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def promo_ativa(promo_dias: str, d: dt.date) -> bool:
    """`promo_dias` = "25-5": do dia 25 até o dia 5 do mês seguinte (a janela pode virar o mês). Vazio = sem promoção."""
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(promo_dias or ""))
    if not m:
        return False
    de, ate = int(m[1]), int(m[2])
    return de <= d.day <= ate if de <= ate else (d.day >= de or d.day <= ate)


def preco_do_dia(c: sqlite3.Row, s, d: dt.date) -> int | None:
    """Preço em centavos do serviço nessa data: o promocional dentro da janela da clínica, senão o normal."""
    promo = s["promo_centavos"] if "promo_centavos" in s.keys() else None  # noqa: SIM118 (sqlite3.Row não aceita `in`)
    if promo is not None and promo_ativa(c["promo_dias"], d):
        return promo
    return s["preco_centavos"]


def assinatura_cfg(c: sqlite3.Row) -> dict:
    try:
        cfg = json.loads(c["assinatura"] or "{}")
    except ValueError:
        return {}
    return cfg if isinstance(cfg, dict) and cfg.get("link") else {}


def configurar(bd, c: sqlite3.Row, campos: dict) -> None:
    """Pix, promoção e assinatura da clínica. Campo ausente fica como está; string vazia desliga."""
    pegar = lambda k: c[k] if campos.get(k) is None else campos[k]
    chave = re.sub(r"[\s().-]", "", str(pegar("pix_chave") or "")) if "@" not in str(pegar("pix_chave") or "") else str(pegar("pix_chave")).strip()
    if chave and not CHAVE_PIX.fullmatch(chave):
        raise Erro(422, "pix_invalido", "chave Pix inválida: celular +55DDDNÚMERO, CPF, CNPJ, e-mail ou chave aleatória")
    promo = str(pegar("promo_dias") or "").strip()
    if promo and not (re.fullmatch(r"\d{1,2}-\d{1,2}", promo) and all(1 <= int(x) <= 31 for x in promo.split("-"))):
        raise Erro(422, "promo_invalida", "promoção: dias do mês no formato 25-5 (do dia 25 ao dia 5)")
    ass = pegar("assinatura") or ""
    ass = ass if isinstance(ass, str) else json.dumps(ass, ensure_ascii=False)
    if ass:
        a = json.loads(ass)
        ok = (isinstance(a, dict) and str(a.get("link", "")).startswith("https://") and int(a.get("preco_centavos", 0)) > 0
              and int(a.get("por_semana", 0)) >= 1 and isinstance(a.get("servicos"), list) and a.get("servicos"))
        if not ok:
            raise Erro(422, "assinatura_invalida", "assinatura: link https, preco_centavos, por_semana >= 1 e lista de servicos (ids)")
    with bd.escrita() as con:
        con.execute("update clinicas set pix_chave=?, promo_dias=?, assinatura=? where id=?", (chave, promo, ass, c["id"]))


def pix_do_agendamento(c: sqlite3.Row, ag: dict) -> str:
    """Pix copia-e-cola com o valor do agendamento e o código como identificador; vazio se não há chave ou valor."""
    if not c["pix_chave"] or not ag.get("valor_centavos"):
        return ""
    return pix.copia_e_cola(c["pix_chave"], c["nome"], c["cidade"] or "BRASIL", ag["valor_centavos"] / 100, txid=ag["codigo"])


# ------------------------------------------------------------------ assinatura

def _consulta_pagar(email: str) -> list[dict]:
    """Estado das assinaturas desse e-mail no Genesis Pagar. Sem configuração, ninguém é assinante (falha fechada)."""
    url, token = os.environ.get("GENESIS_PAGAR_URL", ""), os.environ.get("GENESIS_PAGAR_TOKEN", "")
    if not url or not token:
        return []
    req = urllib.request.Request(f"{url.rstrip('/')}/api/assinaturas?" + urllib.parse.urlencode({"email": email}),
                                 headers={"Authorization": f"Bearer {token}", "User-Agent": "agenda-clinica"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read()).get("assinaturas", [])
    except (OSError, ValueError):
        return []


CONSULTA = {"fn": _consulta_pagar}  # trocável nos testes: nenhum teste fala com o Genesis Pagar de verdade


def assinante(c: sqlite3.Row, email: str) -> bool:
    cfg = assinatura_cfg(c)
    if not cfg or not email:
        return False
    link_id = cfg["link"].rstrip("/").rsplit("/", 1)[-1]
    return any(a.get("acesso") and a.get("link") == link_id for a in CONSULTA["fn"](email.strip().lower()))


def usos_na_semana(con: sqlite3.Connection, c: sqlite3.Row, email: str, d: dt.date) -> int:
    seg = d - dt.timedelta(days=d.weekday())
    return con.execute("select count(*) from agendamentos where clinica_id=? and lower(paciente_email)=? and pagamento='assinatura' "
                       "and status='confirmado' and data between ? and ?",
                       (c["id"], email.strip().lower(), seg.isoformat(), (seg + dt.timedelta(days=6)).isoformat())).fetchone()[0]


def decidir(con: sqlite3.Connection, c: sqlite3.Row, s, email: str, d: dt.date, eh_assinante: bool) -> tuple[int | None, str]:
    """(valor em centavos, forma de pagamento) de um agendamento novo, dentro da transação que o grava."""
    cfg = assinatura_cfg(c)
    if eh_assinante and s["id"] in cfg.get("servicos", []) and usos_na_semana(con, c, email, d) < int(cfg["por_semana"]):
        return 0, "assinatura"
    valor = preco_do_dia(c, s, d)
    if not valor:
        return valor, ""
    return valor, "pix_pendente" if c["pix_chave"] else "no_local"


def marcar_pago(bd, c: sqlite3.Row, ag_id: int) -> None:
    with bd.escrita() as con:
        n = con.execute("update agendamentos set pagamento='pago', atualizado=? where id=? and clinica_id=? and pagamento in ('pix_pendente','no_local')",
                        (dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), int(ag_id), c["id"])).rowcount
        if not n:
            raise Erro(409, "sem_pagamento_pendente", "este agendamento não tem pagamento pendente")
        con.execute("insert into eventos(agendamento_id,quando,tipo,detalhe) values(?,?,?,?)",
                    (int(ag_id), dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "pago", "painel"))
