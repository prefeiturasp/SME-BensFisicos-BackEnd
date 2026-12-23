from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from bem_patrimonial import constants
from bem_patrimonial.models import (
    BaixaFisicaBemPatrimonial,
    BaixaFisicaBensItem,
    BemPatrimonial,
    TransferenciaBemPatrimonial,
    TransferenciaBensItem,
)
from dados_comuns.context import audit_as
from dados_comuns.tests.auth_test_utils import auth_kwargs
from dados_comuns.tests.factories import criar_ua, criar_uo
from usuario.constants import GRUPO_GESTOR_PATRIMONIO, GRUPO_OPERADOR_INVENTARIO


class BemPatrimonialViewSetTest(TestCase):
    def setUp(self):
        user_model = get_user_model()

        self.user = user_model.objects.create_superuser(
            username="admin",
            email="admin@example.com",
            **auth_kwargs("admin123"),
        )

        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.uo = criar_uo(codigo="110", nome="UO 110")
        self.ua = criar_ua(nome="UA Teste", uo=self.uo)

        self.user.unidade_administrativa = self.ua
        self.user.save()

        self.grupo_operador = Group.objects.get_or_create(name=GRUPO_OPERADOR_INVENTARIO)[0]

    def _mk_bem(self, **kwargs):
        count = BemPatrimonial.objects.count() + 1
        data = {
            "nome": f"Item {count}",
            "numero_patrimonial": f"000.00000000{count:02d}-0",
            "descricao": "Desc",
            "valor_unitario": 1.00,
            "marca": "M",
            "modelo": "X",
            "numero_processo": "PROC-1",
            "numero_formato_antigo": False,
            "sem_numeracao": False,
            "criado_por": self.user,
            "unidade_administrativa": self.ua,
            "status": constants.AGUARDANDO_APROVACAO,
        }
        data.update(kwargs)
        return BemPatrimonial.objects.create(**data)

    def _vincular_baixa_fisica_aceita(self, bem, data_baixa):
        baixa = BaixaFisicaBemPatrimonial.objects.create(
            unidade_administrativa_origem=self.ua,
            numero_processo_baixa="PROC-BAIXA",
            status=constants.ACEITA,
            criado_por=self.user,
            data_baixa=data_baixa,
        )
        BaixaFisicaBensItem.objects.create(baixa=baixa, bem=bem)

    def _criar_cenario_baixados(self):
        ano_corrente = timezone.localdate().year
        ativo = self._mk_bem(
            nome="Bem ativo",
            numero_patrimonial="000.000000701-0",
            status=constants.APROVADO,
        )
        vigente = self._mk_bem(
            nome="Bem baixado vigente",
            numero_patrimonial="000.000000702-0",
            status=constants.BAIXA_FISICA,
        )
        self._vincular_baixa_fisica_aceita(vigente, date(ano_corrente, 1, 1))
        antigo = self._mk_bem(
            nome="Bem baixado antigo",
            numero_patrimonial="000.000000703-0",
            status=constants.BAIXA_FISICA,
        )
        self._vincular_baixa_fisica_aceita(antigo, date(ano_corrente - 2, 12, 31))
        transferido = self._mk_bem(
            nome="Bem transferido",
            numero_patrimonial="000.000000704-0",
            status=constants.TRANSFERIDO,
        )
        return ativo, vigente, antigo, transferido
      
    def _criar_ua_externa(self, codigo="299", nome="UA Externa"):
        outra_uo = criar_uo(codigo=codigo, nome=f"UO {codigo}")
        return criar_ua(nome=nome, uo=outra_uo)

    def test_list_bens(self):
        self._mk_bem()
        self._mk_bem()

        url = reverse("bens-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.data)

    def test_relatorio_exporta_todos_os_bens_filtrados_sem_paginacao(self):
        outra_uo = criar_uo(codigo="211", nome="UO Selecionada")
        outra_ua = criar_ua(nome="UA Selecionada", uo=outra_uo)
        ua_fora = criar_ua(nome="UA fora do filtro", uo=self.uo)
        primeiro = self._mk_bem(nome="Mesa A", status=constants.APROVADO)
        segundo = self._mk_bem(nome="Mesa B", status=constants.APROVADO, unidade_administrativa=outra_ua)
        self._mk_bem(nome="Mesa C", status=constants.APROVADO, unidade_administrativa=ua_fora)
        self._mk_bem(nome="Cadeira", status=constants.APROVADO)
        self._mk_bem(nome="Mesa pendente")
        filtros = {
            "search": "Mesa",
            "status": constants.APROVADO,
            "unidade_administrativa": self.ua.pk,
            "unidade_orcamentaria": outra_uo.pk,
            "busca_geral_uos": "true",
            "ordering": "-nome",
            "page_size": 1,
        }

        lista = self.client.get(reverse("bens-list"), filtros)
        self.assertEqual(lista.status_code, 200)
        self.assertEqual(lista.data["count"], 2)
        with patch("bem_patrimonial.views.PDFFormat.gerar_pdf", return_value=b"%PDF-teste") as gerar_pdf:
            response = self.client.get(reverse("bens-relatorio"), filtros)
            self.assertEqual(response.status_code, 200)
            queryset = gerar_pdf.call_args.args[0]
            self.assertEqual(list(queryset.values_list("pk", flat=True)), [segundo.pk, primeiro.pk])

    def test_relatorio_nao_exporta_bens_fora_do_escopo_padrao(self):
        outra_uo = criar_uo(codigo="211", nome="UO Externa")
        outra_ua = criar_ua(nome="UA Externa", uo=outra_uo)
        permitido = self._mk_bem(status=constants.APROVADO)
        self._mk_bem(status=constants.APROVADO, unidade_administrativa=outra_ua)

        with patch("bem_patrimonial.views.PDFFormat.gerar_pdf", return_value=b"%PDF-teste") as gerar_pdf:
            response = self.client.get(reverse("bens-relatorio"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(list(gerar_pdf.call_args.args[0].values_list("pk", flat=True)), [permitido.pk])

    def test_relatorio_retorna_pdf_e_respeita_filtro_de_baixados(self):
        ano_corrente = timezone.localdate().year
        ativo = self._mk_bem(nome="Mesa ativa", status=constants.APROVADO)
        baixado_vigente = self._mk_bem(nome="Mesa baixada vigente", status=constants.BAIXA_FISICA)
        self._vincular_baixa_fisica_aceita(baixado_vigente, date(ano_corrente, 1, 1))
        baixado_antigo = self._mk_bem(nome="Mesa baixada antiga", status=constants.BAIXA_FISICA)
        self._vincular_baixa_fisica_aceita(baixado_antigo, date(ano_corrente - 2, 12, 31))
        url = reverse("bens-relatorio")

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("relatorio-bens-patrimoniais.pdf", response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF-"))
        with patch("bem_patrimonial.views.PDFFormat.gerar_pdf", return_value=b"%PDF-teste") as gerar_pdf:
            for params, ids in (
                ({}, [ativo.pk, baixado_vigente.pk]),
                ({"bens_baixados": "true"}, [baixado_antigo.pk]),
            ):
                with self.subTest(params=params):
                    response = self.client.get(url, params)
                    self.assertEqual(response.status_code, 200)
                    self.assertCountEqual(list(gerar_pdf.call_args.args[0].values_list("pk", flat=True)), ids)

    def test_list_bens_com_param_bens_baixados(self):
        _, _, antigo, _ = self._criar_cenario_baixados()
        url = reverse("bens-list")
        response = self.client.get(url, {"bens_baixados": "true"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([bem["id"] for bem in response.data["results"]], [antigo.pk])

    def test_list_bens_sem_status_exibe_baixado_do_ano_vigente_e_oculta_antigos_e_transferidos(self):
        ativo, vigente, _, _ = self._criar_cenario_baixados()

        response = self.client.get(reverse("bens-list"))

        self.assertEqual(response.status_code, 200)
        ids = {bem["id"] for bem in response.data["results"]}
        self.assertEqual(ids, {ativo.pk, vigente.pk})

    def test_list_bens_com_search_exibe_baixado_do_ano_vigente_por_numero_e_nome(self):
        _, vigente, _, _ = self._criar_cenario_baixados()
        url = reverse("bens-list")

        for params in (
            {"search": vigente.numero_patrimonial},
            {"search": "baixado vigente"},
        ):
            with self.subTest(params=params):
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual([bem["id"] for bem in response.data["results"]], [vigente.pk])

        response_antigo = self.client.get(url, {"search": "baixado antigo"})
        self.assertEqual(response_antigo.status_code, 200)
        self.assertEqual(response_antigo.data["results"], [])

    def test_list_bens_com_status_explicito_mantem_retorno_atual(self):
        _, vigente, antigo, transferido = self._criar_cenario_baixados()
        url = reverse("bens-list")

        por_baixa = self.client.get(url, {"status": constants.BAIXA_FISICA})
        self.assertEqual(por_baixa.status_code, 200)
        self.assertCountEqual(
            [bem["id"] for bem in por_baixa.data["results"]],
            [vigente.pk, antigo.pk],
        )

        por_transferido = self.client.get(url, {"status": constants.TRANSFERIDO})
        self.assertEqual(por_transferido.status_code, 200)
        self.assertEqual([bem["id"] for bem in por_transferido.data["results"]], [transferido.pk])

    def test_list_bens_com_bens_baixados_e_search_respeita_recorte(self):
        _, vigente, antigo, _ = self._criar_cenario_baixados()
        url = reverse("bens-list")

        response = self.client.get(url, {"bens_baixados": "true", "search": "baixado"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([bem["id"] for bem in response.data["results"]], [antigo.pk])

        por_numero = self.client.get(
            url,
            {"bens_baixados": "true", "search": antigo.numero_patrimonial},
        )
        self.assertEqual(por_numero.status_code, 200)
        self.assertEqual([bem["id"] for bem in por_numero.data["results"]], [antigo.pk])

        por_vigente = self.client.get(
            url,
            {"bens_baixados": "true", "search": vigente.numero_patrimonial},
        )
        self.assertEqual(por_vigente.status_code, 200)
        self.assertEqual(por_vigente.data["results"], [])

    def test_list_bens_com_busca_geral_uos_exibe_uo_externa(self):
        outra_uo = criar_uo(codigo="210", nome="UO Externa")
        outra_ua = criar_ua(nome="UA Externa", uo=outra_uo)

        operador = get_user_model().objects.create_user(
            username="operador_uo_local",
            email="operador_uo_local@test.com",
            **auth_kwargs("test123"),
            unidade_orcamentaria=self.uo,
            unidade_administrativa=self.ua,
            is_staff=True,
        )
        operador.groups.add(self.grupo_operador)
        operador.unidades_administrativas.add(self.ua)

        BemPatrimonial.objects.create(
            nome="Bem externo",
            numero_patrimonial="000.000000999-0",
            descricao="Desc",
            valor_unitario=1.00,
            marca="M",
            modelo="X",
            numero_processo="PROC-X",
            numero_formato_antigo=False,
            sem_numeracao=False,
            criado_por=self.user,
            unidade_administrativa=outra_ua,
            status=constants.APROVADO,
        )

        client = APIClient()
        client.force_authenticate(operador)

        url = reverse("bens-list")
        sem_busca_geral = client.get(url)
        com_busca_geral = client.get(url, {"busca_geral_uos": "true"})

        self.assertEqual(sem_busca_geral.status_code, 200)
        self.assertEqual(com_busca_geral.status_code, 200)
        self.assertEqual(sem_busca_geral.data["count"], 0)
        self.assertEqual(com_busca_geral.data["count"], 1)

    def test_list_busca_com_resultado_no_escopo_retorna_apenas_bem_do_escopo(self):
        url = reverse("bens-list")
        ua_externa = self._criar_ua_externa()
        local = self._mk_bem(
            nome="Notebook Local",
            numero_patrimonial="000.000000600-0",
            status=constants.APROVADO,
        )
        self._mk_bem(
            nome="Notebook Externo",
            numero_patrimonial="000.000000601-0",
            status=constants.APROVADO,
            unidade_administrativa=ua_externa,
        )

        for termo in ("Notebook", "000.0000006"):
            with self.subTest(termo=termo):
                response = self.client.get(url, {"search": termo})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual([bem["id"] for bem in response.data["results"]], [local.pk])

    def test_list_busca_sem_resultado_no_escopo_amplia_para_outra_uo(self):
        url = reverse("bens-list")
        ua_externa = self._criar_ua_externa()
        self._mk_bem(nome="Cadeira Local", numero_patrimonial="000.000000610-0", status=constants.APROVADO)
        externo = self._mk_bem(
            nome="Projetor Externo",
            numero_patrimonial="123.456789000-0",
            status=constants.APROVADO,
            unidade_administrativa=ua_externa,
        )

        for termo in ("Projetor", "123.456789000-0"):
            with self.subTest(termo=termo):
                response = self.client.get(url, {"search": termo})

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual([bem["id"] for bem in response.data["results"]], [externo.pk])

    def test_list_busca_sem_correspondencia_retorna_lista_vazia(self):
        ua_externa = self._criar_ua_externa()
        self._mk_bem(nome="Cadeira Local", status=constants.APROVADO)
        self._mk_bem(nome="Projetor Externo", status=constants.APROVADO, unidade_administrativa=ua_externa)

        response = self.client.get(reverse("bens-list"), {"search": "inexistente"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_list_sem_termo_de_busca_nao_amplia_escopo(self):
        url = reverse("bens-list")
        ua_externa = self._criar_ua_externa()
        local = self._mk_bem(nome="Cadeira Local", status=constants.APROVADO)
        self._mk_bem(nome="Projetor Externo", status=constants.APROVADO, unidade_administrativa=ua_externa)

        for params in ({}, {"search": ""}, {"search": "   "}):
            with self.subTest(params=params):
                response = self.client.get(url, params)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual([bem["id"] for bem in response.data["results"]], [local.pk])

    def test_list_busca_geral_uos_true_continua_retornando_todas_as_uos(self):
        url = reverse("bens-list")
        ua_externa = self._criar_ua_externa()
        local = self._mk_bem(nome="Notebook Local", status=constants.APROVADO)
        externo = self._mk_bem(
            nome="Notebook Externo",
            status=constants.APROVADO,
            unidade_administrativa=ua_externa,
        )

        response = self.client.get(url, {"search": "Notebook", "busca_geral_uos": "true"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual({bem["id"] for bem in response.data["results"]}, {local.pk, externo.pk})

    def test_list_busca_ampliada_mantem_demais_filtros(self):
        url = reverse("bens-list")
        ua_externa = self._criar_ua_externa()
        self._mk_bem(nome="Cadeira Local", status=constants.APROVADO)
        externo_aprovado = self._mk_bem(
            nome="Projetor Externo",
            numero_patrimonial="123.456789100-0",
            status=constants.APROVADO,
            unidade_administrativa=ua_externa,
        )
        self._mk_bem(
            nome="Projetor Externo Pendente",
            numero_patrimonial="123.456789101-0",
            status=constants.AGUARDANDO_APROVACAO,
            unidade_administrativa=ua_externa,
        )

        response = self.client.get(url, {"search": "Projetor", "status": constants.APROVADO})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual([bem["id"] for bem in response.data["results"]], [externo_aprovado.pk])

    def test_operador_pode_visualizar_detalhe_de_bem_externo(self):
        outra_uo = criar_uo(codigo="211", nome="UO Externa 2")
        outra_ua = criar_ua(nome="UA Externa 2", uo=outra_uo)

        operador = get_user_model().objects.create_user(
            username="operador_view_externo",
            email="operador_view_externo@test.com",
            **auth_kwargs("test123"),
            unidade_orcamentaria=self.uo,
            unidade_administrativa=self.ua,
            is_staff=True,
        )
        operador.groups.add(self.grupo_operador)
        operador.unidades_administrativas.add(self.ua)

        bem_externo = BemPatrimonial.objects.create(
            nome="Bem externo detalhe",
            numero_patrimonial="000.000000998-0",
            descricao="Desc",
            valor_unitario=1.00,
            marca="M",
            modelo="X",
            numero_processo="PROC-Y",
            numero_formato_antigo=False,
            sem_numeracao=False,
            criado_por=self.user,
            unidade_administrativa=outra_ua,
            status=constants.APROVADO,
        )

        client = APIClient()
        client.force_authenticate(operador)

        response = client.get(reverse("bens-detail", args=[bem_externo.id]))
        self.assertEqual(response.status_code, 200)

    def test_operador_nao_pode_editar_bem_externo(self):
        outra_uo = criar_uo(codigo="212", nome="UO Externa 3")
        outra_ua = criar_ua(nome="UA Externa 3", uo=outra_uo)

        operador = get_user_model().objects.create_user(
            username="operador_edit_externo",
            email="operador_edit_externo@test.com",
            **auth_kwargs("test123"),
            unidade_orcamentaria=self.uo,
            unidade_administrativa=self.ua,
            is_staff=True,
        )
        operador.groups.add(self.grupo_operador)
        operador.unidades_administrativas.add(self.ua)

        bem_externo = BemPatrimonial.objects.create(
            nome="Bem externo sem edição",
            numero_patrimonial="000.000000997-0",
            descricao="Desc",
            valor_unitario=1.00,
            marca="M",
            modelo="X",
            numero_processo="PROC-Z",
            numero_formato_antigo=False,
            sem_numeracao=False,
            criado_por=self.user,
            unidade_administrativa=outra_ua,
            status=constants.APROVADO,
        )

        client = APIClient()
        client.force_authenticate(operador)

        response = client.patch(
            reverse("bens-detail", args=[bem_externo.id]),
            {"nome": "Novo nome"},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_aprovar_bens_sucesso(self):
        bem1 = self._mk_bem()
        bem2 = self._mk_bem()

        url = reverse("bens-aprovar-bens")
        response = self.client.post(url, {"ids": [bem1.id, bem2.id]}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["aprovados"], 2)

        bem1.refresh_from_db()
        self.assertEqual(bem1.status, constants.APROVADO)

    def test_aprovar_bens_sem_ids_retorna_400(self):
        url = reverse("bens-aprovar-bens")
        response = self.client.post(url, {"ids": []}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("ids", response.data)

    def test_aprovar_bens_quando_nenhum_aguardando(self):
        bem = self._mk_bem(status=constants.APROVADO)

        url = reverse("bens-aprovar-bens")
        response = self.client.post(url, {"ids": [bem.id]}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["aprovados"], 0)
        self.assertEqual(response.data["ignorados"], 1)

    def test_aprovar_bens_misturado(self):
        bem_ok = self._mk_bem(status=constants.AGUARDANDO_APROVACAO)
        bem_ign = self._mk_bem(status=constants.APROVADO)

        url = reverse("bens-aprovar-bens")
        response = self.client.post(url, {"ids": [bem_ok.id, bem_ign.id]}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["aprovados"], 1)
        self.assertEqual(response.data["ignorados"], 1)

    def test_reprovar_bens_sucesso(self):
        bem1 = self._mk_bem()
        bem2 = self._mk_bem()

        url = reverse("bens-reprovar-bens")
        response = self.client.post(url, {"ids": [bem1.id, bem2.id]}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["reprovados"], 2)

        bem1.refresh_from_db()
        self.assertEqual(bem1.status, constants.NAO_APROVADO)

    def test_reprovar_bens_sem_ids_retorna_400(self):
        url = reverse("bens-reprovar-bens")
        response = self.client.post(url, {"ids": None}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_reprovar_bens_quando_nenhum_aguardando(self):
        bem = self._mk_bem(status=constants.APROVADO)

        url = reverse("bens-reprovar-bens")
        response = self.client.post(url, {"ids": [bem.id]}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["reprovados"], 0)
        self.assertEqual(response.data["ignorados"], 1)


class CreateMultiViewSetTest(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_superuser(
            username="admin_multi_vs",
            email="admin_multi_vs@example.com",
            **auth_kwargs("admin123"),
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

        self.uo = criar_uo(codigo="300", nome="UO 300")
        self.ua = criar_ua(nome="UA Multi VS", uo=self.uo)

        self.user.unidade_administrativa = self.ua
        self.user.save()

    def _url(self):
        return reverse("bens-create-multi")

    def _payload(self, multi_payload=None):
        return {
            "unidade_administrativa": self.ua.id,
            "nome": "Cadeira",
            "descricao": "Cadeira ergonômica",
            "valor_unitario": "500,00",
            "marca": "Flexform",
            "modelo": "Ergo500",
            "multi_payload": (
                multi_payload
                if multi_payload is not None
                else [
                    {
                        "numero_patrimonial": "000.000000100-0",
                        "numero_formato_antigo": False,
                        "sem_numeracao": False,
                        "localizacao": "Sala 1",
                        "numero_processo": "PROC-01",
                    }
                ]
            ),
        }

    def test_create_multi_retorna_201(self):
        response = self.client.post(self._url(), self._payload(), format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["count"], 1)

    def test_create_multi_cria_bens_no_banco(self):
        self.client.post(self._url(), self._payload(), format="json")
        self.assertEqual(
            BemPatrimonial.objects.filter(numero_patrimonial="000.000000100-0").count(),
            1,
        )

    def test_create_multi_numero_processo_e_gravado_por_item(self):
        self.client.post(self._url(), self._payload(), format="json")
        bem = BemPatrimonial.objects.get(numero_patrimonial="000.000000100-0")
        self.assertEqual(bem.numero_processo, "PROC-01")

    def test_create_multi_numero_processo_pode_ser_distinto_por_item(self):
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "000.000000201-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "Sala 1",
                    "numero_processo": "PROC-A",
                },
                {
                    "numero_patrimonial": "000.000000202-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "Sala 2",
                    "numero_processo": "PROC-B",
                },
            ]
        )
        self.client.post(self._url(), payload, format="json")

        bem_a = BemPatrimonial.objects.get(numero_patrimonial="000.000000201-0")
        bem_b = BemPatrimonial.objects.get(numero_patrimonial="000.000000202-0")
        self.assertEqual(bem_a.numero_processo, "PROC-A")
        self.assertEqual(bem_b.numero_processo, "PROC-B")

    def test_create_multi_numero_processo_e_opcional(self):
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "000.000000300-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "Sala 1",
                }
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 201)
        bem = BemPatrimonial.objects.get(numero_patrimonial="000.000000300-0")
        self.assertEqual(bem.numero_processo, "")

    def test_create_multi_status_aguardando_aprovacao(self):
        self.client.post(self._url(), self._payload(), format="json")
        bem = BemPatrimonial.objects.get(numero_patrimonial="000.000000100-0")
        self.assertEqual(bem.status, constants.AGUARDANDO_APROVACAO)

    def test_create_multi_criado_por_e_ua_corretos(self):
        self.client.post(self._url(), self._payload(), format="json")
        bem = BemPatrimonial.objects.get(numero_patrimonial="000.000000100-0")
        self.assertEqual(bem.criado_por, self.user)
        self.assertEqual(bem.unidade_administrativa, self.ua)

    def test_create_multi_multiplos_bens(self):
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "000.000000101-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "Sala 1",
                },
                {
                    "numero_patrimonial": "000.000000102-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "Sala 2",
                },
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(
            BemPatrimonial.objects.filter(numero_patrimonial__in=["000.000000101-0", "000.000000102-0"]).count(),
            2,
        )

    def test_create_multi_sem_numeracao(self):
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "",
                    "numero_formato_antigo": False,
                    "sem_numeracao": True,
                    "localizacao": "",
                }
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 201)

    def test_create_multi_numero_invalido_retorna_400_com_erros_por_linha(self):
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "INVALIDO",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                }
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("linhas", response.data)
        self.assertIn("0", response.data["linhas"])

    def test_create_multi_duplicata_no_banco_retorna_400(self):
        BemPatrimonial.objects.create(
            nome="Existente",
            descricao="Desc",
            valor_unitario=1,
            marca="M",
            modelo="X",
            numero_patrimonial="000.000000110-0",
            numero_formato_antigo=False,
            sem_numeracao=False,
            unidade_administrativa=self.ua,
            criado_por=self.user,
            status=constants.AGUARDANDO_APROVACAO,
        )
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "000.000000110-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                }
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("linhas", response.data)

    def test_create_multi_duplicata_no_payload_retorna_400(self):
        numero = "000.000000120-0"
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": numero,
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                },
                {
                    "numero_patrimonial": numero,
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                },
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("linhas", response.data)

    def test_create_multi_rollback_se_algum_invalido(self):
        """Nenhum bem é persistido se qualquer linha for inválida."""
        count_antes = BemPatrimonial.objects.count()
        payload = self._payload(
            multi_payload=[
                {
                    "numero_patrimonial": "000.000000130-0",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                },
                {
                    "numero_patrimonial": "INVALIDO",
                    "numero_formato_antigo": False,
                    "sem_numeracao": False,
                    "localizacao": "",
                },
            ]
        )
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(BemPatrimonial.objects.count(), count_antes)

    def test_create_multi_payload_vazio_retorna_400(self):
        payload = self._payload(multi_payload=[])
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)

    def test_create_multi_campo_base_obrigatorio_faltando_retorna_400(self):
        payload = self._payload()
        del payload["nome"]
        response = self.client.post(self._url(), payload, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("nome", response.data)


class BemPatrimonialTransferidoHistoricoViewSetTest(TestCase):
    def setUp(self):
        user_model = get_user_model()
        grupo_gestor = Group.objects.get_or_create(name=GRUPO_GESTOR_PATRIMONIO)[0]

        self.uo_origem = criar_uo(codigo="410", nome="UO Origem")
        self.ua_origem = criar_ua(nome="UA Origem", uo=self.uo_origem, codigo="410.001")

        self.uo_destino = criar_uo(codigo="420", nome="UO Destino")
        self.ua_destino_transferencia = criar_ua(
            nome="UA Destino Transferencia",
            uo=self.uo_destino,
            codigo="420.001",
        )
        self.ua_destino_usuario = criar_ua(
            nome="UA Destino Usuario",
            uo=self.uo_destino,
            codigo="420.002",
        )

        self.gestor_origem = user_model.objects.create_user(
            username="gestor_origem_viewset",
            email="gestor.origem.viewset@test.com",
            **auth_kwargs("123456"),
            unidade_orcamentaria=self.uo_origem,
            unidade_administrativa=self.ua_origem,
            is_staff=True,
        )
        self.gestor_origem.groups.add(grupo_gestor)

        self.gestor_destino = user_model.objects.create_user(
            username="gestor_destino_viewset",
            email="gestor.destino.viewset@test.com",
            **auth_kwargs("123456"),
            unidade_orcamentaria=self.uo_destino,
            unidade_administrativa=self.ua_destino_usuario,
            is_staff=True,
        )
        self.gestor_destino.groups.add(grupo_gestor)

        self.bem = BemPatrimonial.objects.create(
            nome="Bem transferido API",
            numero_patrimonial="000.000000901-0",
            descricao="Desc",
            valor_unitario=1.00,
            marca="M",
            modelo="X",
            numero_processo="PROC-T",
            numero_formato_antigo=False,
            sem_numeracao=False,
            criado_por=self.gestor_origem,
            unidade_administrativa=self.ua_origem,
            status=constants.APROVADO,
        )
        self.transferencia = TransferenciaBemPatrimonial.objects.create(
            unidade_orcamentaria_origem=self.uo_origem,
            unidade_orcamentaria_destino=self.uo_destino,
            unidade_administrativa_destino=self.ua_destino_transferencia,
            numero_processo="SEI-VIEWSET",
            criado_por=self.gestor_origem,
        )
        TransferenciaBensItem.objects.create(
            transferencia=self.transferencia,
            bem=self.bem,
        )
        with audit_as(self.gestor_origem):
            self.transferencia.efetivar_transferencia(self.gestor_origem)

    def test_origem_pode_consultar_detalhe_de_bem_transferido(self):
        client = APIClient()
        client.force_authenticate(self.gestor_origem)

        response = client.get(reverse("bens-detail", args=[self.bem.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], self.bem.pk)

    def test_listagem_oculta_bem_transferido_por_padrao(self):
        client = APIClient()
        client.force_authenticate(self.gestor_origem)

        response = client.get(reverse("bens-list"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.bem.pk, [bem["id"] for bem in response.data["results"]])

    def test_listagem_exibe_bem_transferido_pelo_status(self):
        client = APIClient()
        client.force_authenticate(self.gestor_origem)
        url = reverse("bens-list")

        por_status = client.get(url, {"status": constants.TRANSFERIDO})

        self.assertEqual(por_status.status_code, 200)
        self.assertEqual(
            [bem["id"] for bem in por_status.data["results"]],
            [self.bem.pk],
        )

    def test_gestor_destino_lista_bem_transferido_da_sua_uo(self):
        client = APIClient()
        client.force_authenticate(self.gestor_destino)

        response = client.get(reverse("bens-list"), {"status": constants.TRANSFERIDO})

        self.assertEqual(response.status_code, 200)
        self.assertEqual([bem["id"] for bem in response.data["results"]], [self.bem.pk])

    def test_operador_visualiza_transferido_fora_da_ua_com_busca_geral(self):
        operador = get_user_model().objects.create_user(
            username="operador_transferido_viewset",
            email="operador.transferido.viewset@test.com",
            **auth_kwargs("123456"),
            unidade_orcamentaria=self.uo_destino,
            unidade_administrativa=self.ua_destino_usuario,
            is_staff=True,
        )
        operador.groups.add(Group.objects.get_or_create(name=GRUPO_OPERADOR_INVENTARIO)[0])
        operador.unidades_administrativas.add(self.ua_destino_usuario)

        client = APIClient()
        client.force_authenticate(operador)
        url = reverse("bens-list")

        sem_busca_geral = client.get(url, {"status": constants.TRANSFERIDO})
        com_busca_geral = client.get(
            url,
            {"status": constants.TRANSFERIDO, "busca_geral_uos": "true"},
        )

        self.assertEqual(sem_busca_geral.status_code, 200)
        self.assertEqual(com_busca_geral.status_code, 200)
        self.assertEqual(sem_busca_geral.data["count"], 0)
        self.assertEqual([bem["id"] for bem in com_busca_geral.data["results"]], [self.bem.pk])

    def test_destino_pode_consultar_historico_de_bem_transferido(self):
        client = APIClient()
        client.force_authenticate(self.gestor_destino)

        response = client.get(reverse("bens-historico", args=[self.bem.pk]))

        self.assertEqual(response.status_code, 200)
