"""Cobrança e conta do cliente (pedido da barbearia Samukka Studio, 17/11/2026): promoção, Pix, assinatura e login por e-mail."""
import datetime as dt
import re
import urllib.parse

import pytest
from conftest import proxima

import cliente as cl
import cobranca as cb
import nucleo as n
import pix

LINK = "https://pagar.genesisinnovation.io/p/abc123"


@pytest.fixture(autouse=True)
def sem_rede(monkeypatch):
    enviados = []
    monkeypatch.setitem(cl.ENVIAR, "fn", lambda para, assunto, texto: enviados.append((para, assunto, texto)) or "simulado")
    monkeypatch.setitem(cl.ENVIAR, "em_segundo_plano", False)
    monkeypatch.setitem(cb.CONSULTA, "fn", lambda email: [])
    return enviados


def _barbearia(bd, clinica, promo=True):
    c = n.clinica_por_slug(bd, "aurora")
    sid = n.salvar_servico(bd, c["id"], {"nome": "Corte", "duracao_min": 30, "preco_centavos": 5000, "promo_centavos": 4000 if promo else None})
    cb.configurar(bd, c, {"pix_chave": "+5554991182586", "promo_dias": "25-5",
                          "assinatura": {"nome": "Assinatura", "preco_centavos": 10000, "por_semana": 1, "servicos": [sid], "link": LINK}})
    return n.clinica_por_slug(bd, "aurora"), sid


def _prof_ana(bd, c):
    return bd.um("select id from profissionais where clinica_id=? and nome like 'Ana%'", (c["id"],))[0]


def _livre(bd, c, sid, dia_semana=1):
    data = proxima(dia_semana)
    h = n.horarios_livres(bd, c, sid, _prof_ana(bd, c), data, data)[0]
    return h["data"], h["hora"]


@pytest.mark.parametrize("dia,ativa", [(25, True), (31, True), (1, True), (5, True), (6, False), (24, False), (15, False)])
def test_promocao_que_vira_o_mes_vale_do_dia_25_ao_dia_5(dia, ativa):
    d = dt.date(2026, 1, 31) if dia == 31 else dt.date(2026, 3, dia)
    assert cb.promo_ativa("25-5", d) is ativa


def test_agendamento_na_promocao_cobra_o_preco_promocional_e_fora_dela_o_normal(bd, clinica):
    c, sid = _barbearia(bd, clinica)
    data, hora = _livre(bd, c, sid)
    ag = n.agendar(bd, c, sid, _prof_ana(bd, c), data, hora, "Leo", "54999990000", "", "web", True)
    esperado = 4000 if cb.promo_ativa("25-5", dt.date.fromisoformat(data)) else 5000
    assert ag["valor_centavos"] == esperado and ag["pagamento"] == "pix_pendente"


def test_pix_do_agendamento_tem_a_chave_o_valor_e_crc_valido(bd, clinica):
    c, sid = _barbearia(bd, clinica)
    data, hora = _livre(bd, c, sid)
    ag = n.agendar(bd, c, sid, _prof_ana(bd, c), data, hora, "Leo", "54999990000", "", "web", True)
    cod = cb.pix_do_agendamento(c, ag)
    assert "+5554991182586" in cod and f"{ag['valor_centavos'] / 100:.2f}" in cod
    assert cod[-4:] == pix.crc16(cod[:-4])


def test_pix_da_agenda_e_copia_fiel_do_funil_aberto_fonte_unica():
    from pathlib import Path
    aqui = Path(__file__).resolve().parents[1]
    assert (aqui / "pix.py").read_bytes() == (aqui.parent / "funil-aberto" / "pix.py").read_bytes()


def test_chave_pix_invalida_e_recusada_antes_de_gravar(bd, clinica):
    c = n.clinica_por_slug(bd, "aurora")
    with pytest.raises(n.Erro) as e:
        cb.configurar(bd, c, {"pix_chave": "54 99182586"})
    assert e.value.codigo == "pix_invalido"


def test_assinante_ativo_tem_um_servico_por_semana_sem_cobrar_e_o_segundo_cobra(bd, clinica, monkeypatch):
    c, sid = _barbearia(bd, clinica)
    monkeypatch.setitem(cb.CONSULTA, "fn", lambda email: [{"acesso": True, "link": "abc123", "email": email}])
    prof = _prof_ana(bd, c)
    data = proxima(1)
    hs = n.horarios_livres(bd, c, sid, prof, data, data)
    a1 = n.agendar(bd, c, sid, prof, data, hs[0]["hora"], "Leo", "54999990000", "leo@x.test", "web", True)
    a2 = n.agendar(bd, c, sid, prof, data, hs[2]["hora"], "Leo", "54999990000", "leo@x.test", "web", True)
    assert (a1["pagamento"], a1["valor_centavos"]) == ("assinatura", 0)
    assert a2["pagamento"] == "pix_pendente" and a2["valor_centavos"] > 0


def test_assinatura_cancelada_ou_de_outro_link_nao_da_corte_gratis(bd, clinica, monkeypatch):
    c, sid = _barbearia(bd, clinica)
    monkeypatch.setitem(cb.CONSULTA, "fn", lambda email: [{"acesso": False, "link": "abc123"}, {"acesso": True, "link": "outro"}])
    data, hora = _livre(bd, c, sid)
    ag = n.agendar(bd, c, sid, _prof_ana(bd, c), data, hora, "Leo", "54999990000", "leo@x.test", "web", True)
    assert ag["pagamento"] == "pix_pendente"


def test_dono_marca_pix_recebido_e_nao_marca_duas_vezes(bd, clinica):
    c, sid = _barbearia(bd, clinica)
    data, hora = _livre(bd, c, sid)
    ag = n.agendar(bd, c, sid, _prof_ana(bd, c), data, hora, "Leo", "54999990000", "", "web", True)
    cb.marcar_pago(bd, c, ag["id"])
    assert bd.um("select pagamento from agendamentos where id=?", (ag["id"],))[0] == "pago"
    with pytest.raises(n.Erro):
        cb.marcar_pago(bd, c, ag["id"])


def _link(enviados):
    return re.search(r"https?://\S+/conta/entrar\?t=\S+", enviados[-1][2])[0]


def test_link_do_email_confirma_a_conta_e_so_vale_uma_vez(bd, clinica, sem_rede):
    c = n.clinica_por_slug(bd, "aurora")
    cl.mandar_link(bd, c, "Leo@X.test", "https://agenda.test")
    tok = urllib.parse.parse_qs(urllib.parse.urlparse(_link(sem_rede)).query)["t"][0]
    sessao = cl.trocar_link(bd, c, tok)
    assert cl.da_sessao(bd, c, sessao)["email"] == "leo@x.test"
    assert bd.um("select confirmado from clientes where email='leo@x.test'")[0]
    with pytest.raises(n.Erro):
        cl.trocar_link(bd, c, tok)


def test_sessao_de_uma_clinica_nao_abre_a_conta_em_outra(bd, clinica, sem_rede):
    c = n.clinica_por_slug(bd, "aurora")
    outra = n.criar_clinica(bd, "Outra", "dono@outra.test", "senha-bem-longa", "outra")
    cl.mandar_link(bd, c, "leo@x.test", "https://agenda.test")
    sessao = cl.trocar_link(bd, c, urllib.parse.parse_qs(urllib.parse.urlparse(_link(sem_rede)).query)["t"][0])
    assert cl.da_sessao(bd, n.clinica_por_slug(bd, outra["slug"]), sessao) is None


def test_historico_do_cliente_traz_so_os_horarios_do_email_dele_com_pagamento(bd, clinica):
    c, sid = _barbearia(bd, clinica)
    prof, data = _prof_ana(bd, c), proxima(1)
    hs = n.horarios_livres(bd, c, sid, prof, data, data)
    n.agendar(bd, c, sid, prof, data, hs[0]["hora"], "Leo", "54999990000", "leo@x.test", "web", True)
    n.agendar(bd, c, sid, prof, data, hs[2]["hora"], "Bia", "54999990001", "bia@x.test", "web", True)
    h = cl.historico(bd, c, "leo@x.test")
    assert len(h) == 1 and h[0]["pagamento"] == "pix_pendente" and h[0]["valor_centavos"] in (4000, 5000)


def test_fluxo_web_agenda_com_email_recebe_pix_confirmacao_e_entra_na_conta(tmp_path, sem_rede):
    import threading

    from test_http import dados_demo, req

    import app as ap
    s, a = ap.servidor(tmp_path, 0, "http://t.test")
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        ap.semear_demo(a.bd)
        c, serv, prof = dados_demo(a)
        n.salvar_servico(a.bd, c["id"], {"id": serv, "nome": "Retorno", "duracao_min": 30, "preco_centavos": 5000})
        cb.configurar(a.bd, c, {"pix_chave": "+5554991182586"})
        porta, seg = s.server_address[1], proxima(1, 3)
        form = {"servico": serv, "profissional": prof, "data": seg, "hora": "08:00", "nome": "Leo", "telefone": "54999990000",
                "email": "leo@x.test", "consentimento": "1"}
        st, html, _ = req(porta, "POST", "/c/demo/agendar", form=form)
        assert st == 201 and "Pix copia e cola" in html and "5554991182586" in html
        para, assunto, texto = sem_rede[-1]
        assert para == "leo@x.test" and "Agendado" in assunto and "Pix copia e cola" in texto
        caminho = urllib.parse.urlparse(_link(sem_rede))
        st, _, r = req(porta, "GET", f"{caminho.path}?{caminho.query}")
        cookie = r.getheader("Set-Cookie")
        assert st in (302, 303) and "Path=/c/demo" in cookie and "HttpOnly" in cookie
        st, html, _ = req(porta, "GET", "/c/demo/conta", cab={"Cookie": cookie.split(";")[0]})
        assert st == 200 and "leo@x.test" in html and "Pix a pagar" in html and "R$ 50,00" in html
        st, html, _ = req(porta, "GET", "/c/demo/conta")
        assert "Receber link de entrada" in html  # sem cookie, não vê o histórico de ninguém
    finally:
        s.shutdown()
        s.server_close()
