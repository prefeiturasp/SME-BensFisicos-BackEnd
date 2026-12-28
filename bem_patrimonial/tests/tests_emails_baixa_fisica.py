from unittest.mock import patch

from django.conf import settings
from django.test import TestCase

from bem_patrimonial import constants
from bem_patrimonial.emails import (
    EMAIL_TEMPLATE_SIMPLE_MESSAGE,
    envia_email_baixa_fisica_aprovada,
    envia_email_baixa_fisica_cancelada,
    envia_email_baixa_fisica_correcao_solicitada,
    envia_email_baixa_fisica_solicitada,
)
from bem_patrimonial.models import BaixaFisicaBemPatrimonial, BaixaFisicaBensItem, BemPatrimonial
from dados_comuns.tests.auth_test_utils import auth_kwargs
from dados_comuns.tests.factories import criar_ua, criar_uo
from usuario.models import Usuario


class EmailsBaixaFisicaTestCase(TestCase):
    def setUp(self):
        self.uo = criar_uo(codigo="100", nome="UO Teste", sigla="UOT")
        self.ua = criar_ua(uo=self.uo, codigo="001", nome="UA Teste", sigla="UAT")
        self.ua_outra = criar_ua(uo=self.uo, codigo="002", nome="Outra UA", sigla="OUT")

        self.criador = Usuario.objects.create_user(
            username="criador_baixa",
            email="criador@test.com",
            nome="Criador Baixa",
            **auth_kwargs("senha123"),
            unidade_administrativa=self.ua,
            unidade_orcamentaria=self.uo,
        )

        self.gestor = Usuario.objects.create_user(
            username="gestor_baixa",
            email="gestor@test.com",
            nome="Gestor Um",
            **auth_kwargs("senha123"),
            unidade_administrativa=self.ua,
            unidade_orcamentaria=self.uo,
        )
        self.gestor.unidades_administrativas.add(self.ua)

        self.gestor_inativo = Usuario.objects.create_user(
            username="gestor_inativo",
            email="inativo@test.com",
            nome="Gestor Inativo",
            **auth_kwargs("senha123"),
            unidade_administrativa=self.ua,
            unidade_orcamentaria=self.uo,
            is_active=False,
        )
        self.gestor_inativo.unidades_administrativas.add(self.ua)

        self.gestor_outra_ua = Usuario.objects.create_user(
            username="gestor_outra_ua",
            email="outra@test.com",
            nome="Gestor Outra UA",
            **auth_kwargs("senha123"),
            unidade_administrativa=self.ua_outra,
            unidade_orcamentaria=self.uo,
        )
        self.gestor_outra_ua.unidades_administrativas.add(self.ua_outra)

        self.bem_1 = BemPatrimonial.objects.create(
            nome="Notebook Dell",
            descricao="Notebook para testes",
            valor_unitario=1000,
            marca="Dell",
            modelo="Latitude",
            numero_processo="PROC-TESTE",
            numero_patrimonial="001.000000001-0",
            unidade_administrativa=self.ua,
            criado_por=self.criador,
            status=constants.APROVADO,
        )
        self.bem_2 = BemPatrimonial.objects.create(
            nome="Monitor LG",
            descricao="Monitor para testes",
            valor_unitario=500,
            marca="LG",
            modelo="24MK430H",
            numero_processo="PROC-TESTE",
            numero_patrimonial="002.000000002-0",
            unidade_administrativa=self.ua,
            criado_por=self.criador,
            status=constants.APROVADO,
        )

        self.baixa = BaixaFisicaBemPatrimonial.objects.create(
            unidade_administrativa_origem=self.ua,
            numero_processo_baixa="6016.2025/0117371-7",
            status=constants.SOLICITADA,
            criado_por=self.criador,
        )
        BaixaFisicaBensItem.objects.create(baixa=self.baixa, bem=self.bem_1)
        BaixaFisicaBensItem.objects.create(baixa=self.baixa, bem=self.bem_2)

    def _url_baixa(self):
        return f"{settings.ADMIN_URL}/bem_patrimonial/baixafisicabempatrimonial/{self.baixa.id}/change/"

    def _assert_contexto_comum(self, mock_send, subject, destinatario):
        mock_send.assert_called_once()
        args = mock_send.call_args.args
        self.assertEqual(args[0], subject)
        self.assertEqual(args[2], EMAIL_TEMPLATE_SIMPLE_MESSAGE)
        self.assertEqual(args[3], destinatario)
        context = args[1]
        self.assertEqual(context["subject"], subject)
        subtitle = context["subtitle"]
        self.assertIn("Unidade Administrativa: 001 - UA Teste\n\n", subtitle)
        self.assertIn("6016.2025/0117371-7", subtitle)
        self.assertIn("- 001.000000001-0 – Notebook Dell", subtitle)
        self.assertIn("- 002.000000002-0 – Monitor LG", subtitle)
        return subtitle

    @patch("bem_patrimonial.emails.email_utils.send_email_ctrl")
    def test_email_solicitada_inclui_ua_e_mantem_destinatarios_e_conteudo(self, mock_send):
        envia_email_baixa_fisica_solicitada(self.baixa)

        subject = "[Bens Físicos] Baixa Física solicitada para aprovação"
        subtitle = self._assert_contexto_comum(mock_send, subject, ["gestor@test.com"])
        self.assertIn("Foi registrada uma solicitação de Baixa Física.", subtitle)
        self.assertEqual(subtitle.count("001 - UA Teste"), 1)
        self.assertIn("Número do processo de Baixa Física: 6016.2025/0117371-7", subtitle)
        self.assertIn("Bens envolvidos:", subtitle)
        self.assertIn(f"Acesse {self._url_baixa()} para analisar a solicitação.", subtitle)

    @patch("bem_patrimonial.emails.email_utils.send_email_ctrl")
    def test_email_aprovada_inclui_ua_e_mantem_destinatario_e_conteudo(self, mock_send):
        envia_email_baixa_fisica_aprovada(self.baixa)

        subject = "[Bens Físicos] Sua Baixa Física foi aprovada"
        subtitle = self._assert_contexto_comum(mock_send, subject, "criador@test.com")
        self.assertIn(
            "A solicitação de Baixa Física de número de processo 6016.2025/0117371-7 foi aprovada.",
            subtitle,
        )
        self.assertIn("Bens baixados:", subtitle)
        self.assertIn(f"Acesse {self._url_baixa()} para visualizar mais detalhes.", subtitle)

    @patch("bem_patrimonial.emails.email_utils.send_email_ctrl")
    def test_email_correcao_solicitada_inclui_ua_e_mantem_destinatario_e_conteudo(self, mock_send):
        envia_email_baixa_fisica_correcao_solicitada(self.baixa, self.gestor)

        subject = "[Bens Físicos] Correção solicitada na sua Baixa Física"
        subtitle = self._assert_contexto_comum(mock_send, subject, "criador@test.com")
        self.assertIn(
            "A solicitação de Baixa Física de número de processo 6016.2025/0117371-7 "
            "foi devolvida para correção por Gestor Um.",
            subtitle,
        )
        self.assertIn("Bens envolvidos:", subtitle)
        self.assertIn(f"Acesse {self._url_baixa()} para realizar as correções necessárias.", subtitle)

    @patch("bem_patrimonial.emails.email_utils.send_email_ctrl")
    def test_email_cancelada_inclui_ua_e_mantem_destinatario_e_conteudo(self, mock_send):
        envia_email_baixa_fisica_cancelada(self.baixa, self.gestor)

        subject = "[Bens Físicos] Sua Baixa Física foi cancelada"
        subtitle = self._assert_contexto_comum(mock_send, subject, "criador@test.com")
        self.assertIn(
            "A solicitação de Baixa Física de número de processo 6016.2025/0117371-7 foi cancelada por Gestor Um.",
            subtitle,
        )
        self.assertIn("Bens envolvidos:", subtitle)
        self.assertIn(f"Acesse {self._url_baixa()} para visualizar mais detalhes.", subtitle)

    @patch("bem_patrimonial.emails.email_utils.send_email_ctrl")
    def test_todos_os_emails_usam_fallback_nome_quando_ua_sem_codigo(self, mock_send):
        self.ua.codigo = ""
        self.ua.save(update_fields=["codigo"])

        envios = [
            ("solicitada", lambda: envia_email_baixa_fisica_solicitada(self.baixa)),
            ("aprovada", lambda: envia_email_baixa_fisica_aprovada(self.baixa)),
            ("correcao", lambda: envia_email_baixa_fisica_correcao_solicitada(self.baixa, self.gestor)),
            ("cancelada", lambda: envia_email_baixa_fisica_cancelada(self.baixa, self.gestor)),
        ]

        for nome, enviar in envios:
            with self.subTest(email=nome):
                mock_send.reset_mock()
                enviar()
                mock_send.assert_called_once()
                subtitle = mock_send.call_args.args[1]["subtitle"]
                self.assertIn("Unidade Administrativa: UA Teste\n\n", subtitle)
                self.assertNotIn("Unidade Administrativa:  - UA Teste", subtitle)
                self.assertNotIn("Unidade Administrativa: - UA Teste", subtitle)
