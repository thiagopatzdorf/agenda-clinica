"""Conta do cliente final, sem senha: o e-mail é o login e a confirmação.

Por que sem senha: quem corta o cabelo uma vez por semana não guarda senha; um link de uso único no e-mail prova que a
pessoa é dona do endereço (é a confirmação pedida) e já abre a página dela. Cada clínica tem as próprias contas e o
cookie vale só em /c/<slug>, então a conta de um estabelecimento não enxerga a de outra.

E-mail sai pelo Resend (RESEND_API_KEY, remetente em EMAIL_REMETENTE). Sem a chave nada sai: o envio fica registrado
como `simulado` na tabela `emails`, e o teste lê o link de lá.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import urllib.request

from nucleo import Erro, _ag_dict

VALIDADE_LINK_MIN, VALIDADE_SESSAO_DIAS = 30, 30


def _agora() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _h(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def email_valido(email: str) -> str:
    email = str(email or "").strip().lower()[:120]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise Erro(422, "email_invalido", "e-mail inválido")
    return email


# ------------------------------------------------------------------ e-mail

def _resend(para: str, assunto: str, texto: str, anexo: tuple[str, str, str] | None = None) -> str:
    chave = os.environ.get("RESEND_API_KEY", "")
    if not chave:
        return "simulado"
    corpo: dict = {"from": os.environ.get("EMAIL_REMETENTE", "Agenda <agenda@genesisinnovation.io>"), "to": [para], "subject": assunto, "text": texto}
    if anexo:  # (nome, conteúdo, tipo): o convite .ics da agenda do dono (calendario.py)
        corpo["attachments"] = [{"filename": anexo[0], "content": base64.b64encode(anexo[1].encode()).decode(), "content_type": anexo[2]}]
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(corpo).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {chave}", "Content-Type": "application/json", "User-Agent": "agenda-clinica"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return "enviado" if r.status in (200, 201) else f"erro {r.status}"
    except OSError as e:
        return f"erro {type(e).__name__}"


ENVIAR = {"fn": _resend, "em_segundo_plano": True}  # trocável nos testes


def enviar(bd, clinica_id: int, para: str, assunto: str, texto: str, anexo: tuple[str, str, str] | None = None) -> None:
    """Registra o e-mail e envia fora da requisição (o Resend lento não segura a página de quem agendou)."""
    with bd.escrita() as con:
        eid = con.execute("insert into emails(clinica_id,para,assunto,texto,status,criado) values(?,?,?,?,?,?)",
                          (clinica_id, para, assunto, texto, "na_fila", _agora().isoformat(timespec="seconds"))).lastrowid

    def mandar():
        st = ENVIAR["fn"](para, assunto, texto, *([anexo] if anexo else []))
        with bd.escrita() as con:
            con.execute("update emails set status=? where id=?", (st, eid))

    threading.Thread(target=mandar, daemon=True).start() if ENVIAR["em_segundo_plano"] else mandar()


# ------------------------------------------------------------------ link mágico e sessão

def _conta(con: sqlite3.Connection, clinica_id: int, email: str) -> int:
    r = con.execute("select id from clientes where clinica_id=? and email=?", (clinica_id, email)).fetchone()
    if r:
        return r[0]
    return con.execute("insert into clientes(clinica_id,email,criado) values(?,?,?)", (clinica_id, email, _agora().isoformat(timespec="seconds"))).lastrowid


def link_de_entrada(bd, c: sqlite3.Row, email: str, base: str) -> str:
    email = email_valido(email)
    tok = secrets.token_urlsafe(24)
    with bd.escrita() as con:
        cid = _conta(con, c["id"], email)
        con.execute("insert into cliente_tokens(hash,cliente_id,tipo,expira) values(?,?,?,?)",
                    (_h(tok), cid, "link", (_agora() + dt.timedelta(minutes=VALIDADE_LINK_MIN)).isoformat(timespec="seconds")))
    return f"{base}/c/{c['slug']}/conta/entrar?t={tok}"


def mandar_link(bd, c: sqlite3.Row, email: str, base: str) -> None:
    link = link_de_entrada(bd, c, email, base)
    enviar(bd, c["id"], email_valido(email), f"Entrar em {c['nome']}",
           f"Olá!\n\nPara ver seus horários e pagamentos em {c['nome']}, abra:\n{link}\n\n"
           f"O link vale {VALIDADE_LINK_MIN} minutos e só funciona uma vez. Se não foi você, ignore este e-mail.")


def trocar_link(bd, c: sqlite3.Row, tok: str) -> str:
    """Link mágico (uso único) vira sessão. Confirmar o e-mail é isto: só quem lê a caixa chega aqui."""
    agora = _agora().isoformat(timespec="seconds")
    with bd.escrita() as con:
        r = con.execute("select t.cliente_id from cliente_tokens t join clientes k on k.id=t.cliente_id where t.hash=? and t.tipo='link' "
                        "and t.expira>? and k.clinica_id=?", (_h(str(tok or "")), agora, c["id"])).fetchone()
        if not r:
            raise Erro(401, "link_invalido", "link expirado ou já usado; peça outro")
        con.execute("delete from cliente_tokens where hash=?", (_h(tok),))
        con.execute("update clientes set confirmado=? where id=? and confirmado is null", (agora, r[0]))
        sessao = secrets.token_urlsafe(32)
        con.execute("insert into cliente_tokens(hash,cliente_id,tipo,expira) values(?,?,?,?)",
                    (_h(sessao), r[0], "sessao", (_agora() + dt.timedelta(days=VALIDADE_SESSAO_DIAS)).isoformat(timespec="seconds")))
    return sessao


def da_sessao(bd, c: sqlite3.Row, sessao: str) -> sqlite3.Row | None:
    if not sessao:
        return None
    return bd.um("select k.* from cliente_tokens t join clientes k on k.id=t.cliente_id where t.hash=? and t.tipo='sessao' and t.expira>? "
                 "and k.clinica_id=?", (_h(sessao), _agora().isoformat(timespec="seconds"), c["id"]))


def sair(bd, sessao: str) -> None:
    with bd.escrita() as con:
        con.execute("delete from cliente_tokens where hash=? and tipo='sessao'", (_h(str(sessao or "")),))


def historico(bd, c: sqlite3.Row, email: str) -> list[dict]:
    """Agendamentos desse e-mail nesta clínica, do mais novo ao mais antigo, com valor e pagamento."""
    rows = bd.ler("select * from agendamentos where clinica_id=? and lower(paciente_email)=? order by data desc, inicio desc limit 200",
                  (c["id"], email.lower()))
    return [{**_ag_dict(bd, r, False), "valor_centavos": r["valor_centavos"], "pagamento": r["pagamento"] or ""} for r in rows]


def confirmar_agendamento(bd, c: sqlite3.Row, ag: dict, email: str, base: str, pix_codigo: str = "") -> None:
    """E-mail de confirmação do agendamento, com o link da conta (que também confirma o e-mail)."""
    link = link_de_entrada(bd, c, email, base)
    valor = f"Valor: R$ {ag['valor_centavos'] / 100:.2f}".replace(".", ",") + "\n" if ag.get("valor_centavos") else ""
    pag = {"assinatura": "Pago pela sua assinatura.\n", "pix_pendente": f"Pix copia e cola:\n{pix_codigo}\n" if pix_codigo else ""}.get(ag.get("pagamento", ""), "")
    enviar(bd, c["id"], email, f"Agendado: {ag['servico']} em {c['nome']}",
           f"Seu horário está marcado.\n\n{ag['servico']} com {ag['profissional']}\n{ag['data'][8:10]}/{ag['data'][5:7]}/{ag['data'][:4]} às {ag['hora']}\n"
           f"{ag['local']} {ag['endereco']}\n{valor}{pag}\nVer, cancelar ou remarcar: {base}/m/{ag['codigo']}\n"
           f"Sua conta (horários e pagamentos): {link}\n")
