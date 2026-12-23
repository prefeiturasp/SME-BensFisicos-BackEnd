# bem_patrimonial/views.py

import os
from collections import defaultdict

import django_filters
import tablib
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models, transaction
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Cast
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET
from django_filters.rest_framework import DjangoFilterBackend, FilterSet
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status as http_status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response

from bem_patrimonial import constants
from bem_patrimonial.formats import PDFFormat
from bem_patrimonial.models import (
    BaixaFisicaBensItem,
    BemPatrimonial,
    MovimentacaoBemPatrimonial,
    TransferenciaBemPatrimonial,
)
from bem_patrimonial.resources_api import BemPatrimonialAPIResource
from bem_patrimonial.serializers.bem_patrimonial_serializers import (
    BemPatrimonialDetailSerializer,
    BemPatrimonialListSerializer,
    BemPatrimonialMultiCreateSerializer,
    ImportacaoBemPatrimonialSerializer,
)
from bem_patrimonial.serializers.historico_serializers import HistoricoGrupoSerializer
from dados_comuns.context import audit_as
from dados_comuns.escopo import (
    filtrar_queryset_bem_por_escopo_com_transferencia,
    filtrar_queryset_por_escopo,
    filtrar_queryset_transferencia_por_escopo,
    uas_acessiveis_para_importacao,
    validar_bem_no_escopo_com_transferencia,
)
from dados_comuns.models import HistoricoGeral
from dados_comuns.permissions import BemPatrimonialPermission

PDF_CONTENT_TYPE = "application/pdf"

# Mapeamento extensão → formato tablib
_EXTENSAO_PARA_FORMATO = {
    ".xlsx": "xlsx",
    ".xls": "xls",
    ".csv": "csv",
}


@login_required
@require_GET
def download_documento_cimbpm(request, pk):
    movimentacao = get_object_or_404(MovimentacaoBemPatrimonial, pk=pk)

    if request.user.is_operador_inventario and not request.user.is_gestor_patrimonio:
        user_ua = request.user.unidade_administrativa

        if (
            movimentacao.unidade_administrativa_origem != user_ua
            and movimentacao.unidade_administrativa_destino != user_ua
        ):
            raise PermissionDenied(
                "Você não tem permissão para acessar este documento. "
                "Operadores só podem baixar documentos de movimentações "
                "relacionadas à sua Unidade Administrativa."
            )

    if not movimentacao.numero_cimbpm:
        raise Http404("Erro: Número CIMBPM não foi gerado para esta movimentação")

    from bem_patrimonial.cimbpm import gerar_pdf_cimbpm

    data_aceite = None
    if movimentacao.aceita and movimentacao.aprovado_por:
        data_aceite = movimentacao.atualizado_em

    try:
        pdf_buffer = gerar_pdf_cimbpm(
            movimentacao,
            data_aceite=data_aceite,
            usuario_gerador=request.user,
            data_geracao=timezone.now(),
        )
    except Exception as e:
        raise Http404(f"Erro ao gerar documento: {str(e)}")

    filename = f"CIMBPM_{movimentacao.numero_cimbpm.replace('.', '_')}.pdf"

    return FileResponse(
        pdf_buffer,
        as_attachment=True,
        filename=filename,
        content_type=PDF_CONTENT_TYPE,
    )


@login_required
@require_GET
def download_documento_ntbpm(request, pk):
    if not request.user.is_gestor_patrimonio:
        raise PermissionDenied(
            "Você não tem permissão para acessar este documento. "
            "Apenas Gestor de Patrimônio pode baixar documentos de transferência."
        )

    transferencia = get_object_or_404(
        filtrar_queryset_transferencia_por_escopo(
            request.user,
            TransferenciaBemPatrimonial.objects.all(),
        ),
        pk=pk,
    )

    if not transferencia.numero_ntbpm:
        raise Http404("Erro: Número NTBPM não foi gerado para esta transferência")

    from bem_patrimonial.ntbpm import gerar_pdf_ntbpm

    try:
        pdf_buffer = gerar_pdf_ntbpm(
            transferencia,
            usuario_gerador=request.user,
            data_geracao=timezone.now(),
        )
    except Exception as e:
        raise Http404(f"Erro ao gerar documento: {str(e)}")

    filename = f"NTBPM_{transferencia.numero_ntbpm.replace('.', '_')}.pdf"

    return FileResponse(
        pdf_buffer,
        as_attachment=True,
        filename=filename,
        content_type=PDF_CONTENT_TYPE,
    )


class _NumberInFilter(django_filters.BaseInFilter, django_filters.NumberFilter):
    """Permite receber uma lista de números (ex.: ?campo=1,2,3)."""


class BemPatrimonialFilter(FilterSet):
    """
    FilterSet do BemPatrimonial.

    O filtro ``unidade_administrativa`` aceita seleção múltipla, permitindo
    consultar simultaneamente vários bens de diferentes Unidades
    Administrativas pertencentes à Unidade Orçamentária do usuário.

    Compatibilidade:
    - Um único valor (``?unidade_administrativa=5``) continua funcionando
      exatamente como antes.
    - Múltiplos valores podem ser enviados de duas formas equivalentes:
        * repetindo o parâmetro: ``?unidade_administrativa=5&unidade_administrativa=8``
        * como lista separada por vírgula: ``?unidade_administrativa=5,8``
    - Quando o parâmetro não é enviado ("Todas as UAs"), o escopo padrão
      aplicado em ``get_queryset`` já restringe os bens à UO do usuário.
    """

    unidade_administrativa = _NumberInFilter(
        field_name="unidade_administrativa_id",
        method="filtrar_unidade_administrativa",
        lookup_expr="in",
    )
    unidade_orcamentaria = _NumberInFilter(method="filtrar_unidade_orcamentaria")

    def filtrar_unidade_administrativa(self, queryset, name, value):
        if self.form.cleaned_data.get("unidade_orcamentaria"):
            return queryset
        return queryset.filter(unidade_administrativa_id__in=value)

    def filtrar_unidade_orcamentaria(self, queryset, name, value):
        # Uma UO inteira e UAs avulsas são seleções alternativas, não cumulativas.
        unidades = models.Q(unidade_administrativa__unidade_orcamentaria_id__in=value)
        uas = self.form.cleaned_data.get("unidade_administrativa")
        if uas:
            unidades |= models.Q(unidade_administrativa_id__in=uas)
        return queryset.filter(unidades)

    class Meta:
        model = BemPatrimonial
        fields = [
            "status",
            "sem_numeracao",
            "numero_formato_antigo",
            "bloqueado_conciliacao",
            "unidade_administrativa",
        ]


@extend_schema_view(
    list=extend_schema(tags=["Bens Patrimoniais"]),
    create=extend_schema(tags=["Bens Patrimoniais"]),
    retrieve=extend_schema(tags=["Bens Patrimoniais"]),
    update=extend_schema(tags=["Bens Patrimoniais"]),
    partial_update=extend_schema(tags=["Bens Patrimoniais"]),
    destroy=extend_schema(tags=["Bens Patrimoniais"]),
    create_multi=extend_schema(tags=["Bens Patrimoniais"]),
    aprovar_bens=extend_schema(tags=["Bens Patrimoniais"]),
    reprovar_bens=extend_schema(tags=["Bens Patrimoniais"]),
    importar=extend_schema(tags=["Bens Patrimoniais"]),
    historico=extend_schema(tags=["Bens Patrimoniais"]),
)
class BemPatrimonialViewSet(viewsets.ModelViewSet):
    permission_classes = [BemPatrimonialPermission]
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]

    filterset_class = BemPatrimonialFilter

    search_fields = [
        "numero_patrimonial",
        "nome",
        "descricao",
        "marca",
        "modelo",
        "localizacao",
        "numero_processo",
        "unidade_administrativa__codigo",
        "unidade_administrativa__nome",
    ]

    ordering_fields = [
        "criado_em",
        "atualizado_em",
        "nome",
        "numero_patrimonial",
        "unidade_administrativa__nome",
        "status",
    ]
    ordering = ["-criado_em"]

    def get_serializer_class(self):
        if self.action == "list":
            return BemPatrimonialListSerializer
        if self.action == "importar":
            return ImportacaoBemPatrimonialSerializer
        return BemPatrimonialDetailSerializer

    def _busca_geral_uos_ativa(self):
        return self.request.query_params.get("busca_geral_uos") in {"1", "true", "True"}

    def _tem_termo_de_busca(self):
        search = self.request.query_params.get("search", "")
        return any(search.replace(",", " ").split())

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if (
            getattr(self, "action", None) == "list"
            and self._tem_termo_de_busca()
            and not self._busca_geral_uos_ativa()
            and not queryset.exists()
        ):
            return super().filter_queryset(self.get_queryset(ignorar_escopo_usuario=True))
        return queryset

    def get_queryset(self, ignorar_escopo_usuario=False):
        qs = BemPatrimonial.objects.select_related(
            "unidade_administrativa",
            "unidade_administrativa__unidade_orcamentaria",
            "criado_por",
        )
        action = getattr(self, "action", None)
        pode_visualizar_fora_escopo = action in {"retrieve", "historico"} and (
            getattr(self.request.user, "is_gestor_patrimonio", False)
            or getattr(self.request.user, "is_operador_inventario", False)
            or getattr(self.request.user, "is_superuser", False)
        )

        if pode_visualizar_fora_escopo or ignorar_escopo_usuario or self._busca_geral_uos_ativa():
            qs = qs.all()
        else:
            qs = filtrar_queryset_bem_por_escopo_com_transferencia(self.request.user, qs)

        baixa_data_sq = (
            BaixaFisicaBensItem.objects.filter(bem_id=OuterRef("pk"))
            .order_by("-baixa__data_baixa")
            .values("baixa__data_baixa")[:1]
        )
        qs = qs.annotate(baixa_data=Subquery(baixa_data_sq))

        bens_baixados = str(self.request.query_params.get("bens_baixados", "")).strip().lower() in {
            "1",
            "true",
            "on",
            "yes",
            "sim",
        }
        if action in {"list", "relatorio"}:
            ano_limite = timezone.localdate().year - 1
            if bens_baixados:
                qs = qs.filter(
                    status=constants.BAIXA_FISICA,
                    baixa_data__year__lt=ano_limite,
                )
            elif self.request.query_params.get("status") not in {
                constants.BAIXA_FISICA,
                constants.TRANSFERIDO,
            }:
                qs = qs.exclude(status=constants.TRANSFERIDO).exclude(
                    status=constants.BAIXA_FISICA,
                    baixa_data__year__lt=ano_limite,
                )

        ct = ContentType.objects.get_for_model(BemPatrimonial)
        pk_as_char = Cast(OuterRef("pk"), output_field=models.CharField())
        hist_qs = HistoricoGeral.objects.filter(
            content_type=ct,
            object_id=pk_as_char,
        ).order_by("-alterado_em")

        qs = qs.annotate(
            audit_last_at=Subquery(hist_qs.values("alterado_em")[:1]),
            audit_last_by_id=Subquery(hist_qs.values("alterado_por_id")[:1]),
        )

        return qs

    def get_object(self):
        obj = super().get_object()

        action = getattr(self, "action", None)
        pode_visualizar_fora_escopo = action in {"retrieve", "historico"} and (
            getattr(self.request.user, "is_gestor_patrimonio", False)
            or getattr(self.request.user, "is_operador_inventario", False)
            or getattr(self.request.user, "is_superuser", False)
        )

        if not pode_visualizar_fora_escopo and not validar_bem_no_escopo_com_transferencia(self.request.user, obj):
            from rest_framework.exceptions import NotFound

            raise NotFound()

        return obj

    def _save_with_audit(self, serializer):
        """Salva o serializer com contexto de auditoria (usado em create e update)."""
        with audit_as(self.request.user):
            serializer.save()

    def perform_create(self, serializer):
        self._save_with_audit(serializer)

    def perform_update(self, serializer):
        self._save_with_audit(serializer)

    def perform_destroy(self, instance):
        with audit_as(self.request.user):
            instance.delete()

    def _validar_gestor(self, request):
        if not (getattr(request.user, "is_gestor_patrimonio", False) or getattr(request.user, "is_superuser", False)):
            raise PermissionDenied(
                "Você não tem permissão para executar esta ação. Restrito ao grupo GESTOR_PATRIMONIO."
            )

    def _get_queryset_escopo(self, request):
        return filtrar_queryset_por_escopo(
            usuario=request.user,
            queryset=BemPatrimonial.objects.all(),
            campo_ua="unidade_administrativa",
        )

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    @extend_schema(tags=["Bens Patrimoniais"], responses={(200, PDF_CONTENT_TYPE): bytes})
    @action(detail=False, methods=["get"], url_path="relatorio")
    def relatorio(self, request):
        bens = self.filter_queryset(self.get_queryset())
        pdf = PDFFormat().gerar_pdf(bens, request)
        return HttpResponse(
            pdf,
            content_type=PDF_CONTENT_TYPE,
            headers={"Content-Disposition": 'attachment; filename="relatorio-bens-patrimoniais.pdf"'},
        )

    @action(detail=False, methods=["post"], url_path="multi")
    def create_multi(self, request):
        serializer = BemPatrimonialMultiCreateSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        vdata = dict(serializer.validated_data)
        multi_payload = vdata.pop("multi_payload")
        base = vdata

        with audit_as(request.user):
            with transaction.atomic():
                bens = []
                for item in multi_payload:
                    sem = item.get("sem_numeracao", False)
                    bem = BemPatrimonial(
                        **base,
                        numero_patrimonial=(None if sem else (item.get("numero_patrimonial") or None)),
                        numero_formato_antigo=item.get("numero_formato_antigo", False),
                        sem_numeracao=sem,
                        localizacao=item.get("localizacao", ""),
                        numero_processo=item.get("numero_processo", ""),
                        criado_por=request.user,
                        status=constants.AGUARDANDO_APROVACAO,
                    )
                    bem.save()
                    bens.append(bem)

        return Response(
            {
                "detail": f"{len(bens)} bem(ns) criado(s) com sucesso.",
                "count": len(bens),
            },
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=["post"], url_path="aprovar")
    def aprovar_bens(self, request):
        self._validar_gestor(request)

        ids = request.data.get("ids")
        if not isinstance(ids, list) or not ids:
            raise DRFValidationError({"ids": 'Envie uma lista de IDs. Ex.: {"ids": [1,2,3]}.'})

        qs_base = self._get_queryset_escopo(request).filter(id__in=ids)

        bens_aguardando = qs_base.filter(status=constants.AGUARDANDO_APROVACAO)
        count_aguardando = bens_aguardando.count()
        count_outros = qs_base.exclude(status=constants.AGUARDANDO_APROVACAO).count()

        if count_aguardando == 0:
            return Response(
                {
                    "detail": "Nenhum bem selecionado está com status 'Aguardando aprovação'.",
                    "aprovados": 0,
                    "ignorados": count_outros,
                },
                status=http_status.HTTP_200_OK,
            )

        with transaction.atomic():
            with audit_as(request.user):
                ids_aguardando = list(bens_aguardando.values_list("id", flat=True))

                BemPatrimonial.objects.filter(id__in=ids_aguardando).update(status=constants.APROVADO)

        return Response(
            {
                "detail": f"{count_aguardando} bem(ns) aprovado(s) com sucesso.",
                "aprovados": count_aguardando,
                "ignorados": count_outros,
            },
            status=http_status.HTTP_200_OK,
        )

    @action(detail=False, methods=["post"], url_path="reprovar")
    def reprovar_bens(self, request):
        self._validar_gestor(request)

        ids = request.data.get("ids")
        if not isinstance(ids, list) or not ids:
            raise DRFValidationError({"ids": 'Envie uma lista de IDs. Ex.: {"ids": [1,2,3]}.'})

        qs_base = self._get_queryset_escopo(request).filter(id__in=ids)

        bens_aguardando = qs_base.filter(status=constants.AGUARDANDO_APROVACAO)
        count_aguardando = bens_aguardando.count()
        count_outros = qs_base.exclude(status=constants.AGUARDANDO_APROVACAO).count()

        if count_aguardando == 0:
            return Response(
                {
                    "detail": "Nenhum bem selecionado está com status 'Aguardando aprovação'.",
                    "reprovados": 0,
                    "ignorados": count_outros,
                },
                status=http_status.HTTP_200_OK,
            )

        with transaction.atomic():
            with audit_as(request.user):
                BemPatrimonial.objects.filter(id__in=bens_aguardando.values_list("id", flat=True)).update(
                    status=constants.NAO_APROVADO
                )

        return Response(
            {
                "detail": f"{count_aguardando} bem(ns) reprovado(s) com sucesso.",
                "reprovados": count_aguardando,
                "ignorados": count_outros,
            },
            status=http_status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=["post"],
        url_path="importar",
        parser_classes=[MultiPartParser, FormParser],
    )
    def importar(self, request):
        """
        POST /api/bens/importar/

        Importa bens patrimoniais em lote a partir de uma planilha XLSX, XLS ou CSV.
        Envia o arquivo no campo `arquivo` via multipart/form-data.

        Status de retorno:
          400 — arquivo ausente, extensão inválida ou tamanho excedido
          403 — usuário sem UA vinculada ou UA inativa
          409 — existe Conciliação em aberto para a UA do usuário
          422 — planilha inválida (vazia, cabeçalho errado, duplicidade,
                valor inválido etc.); sempre acompanha erros_por_linha padronizado
          201 — importação realizada com sucesso (tudo ou nada)

        Regras:
        - Apenas 6 colunas aceitas: numero_patrimonial, nome, descricao,
          valor_unitario, marca, modelo.
        - Tudo ou nada: qualquer erro rejeita a carga inteira.
        - UA sempre a do usuário autenticado.
        - Status inicial conforme o perfil de quem importa:
            * Gestor de Patrimônio/superusuário: bens entram Aprovados,
              disponíveis imediatamente na listagem da UA.
            * Operador de Inventário: bens entram Aguardando Aprovação.
        - marca e modelo vazios são normalizados para "-".
        """
        input_serializer = ImportacaoBemPatrimonialSerializer(data=request.data)
        if not input_serializer.is_valid():
            return Response(
                {
                    "detail": "Arquivo inválido.",
                    "erros": input_serializer.errors,
                },
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        arquivo = input_serializer.validated_data["arquivo"]

        # Resolve a UA de destino ANTES de qualquer validação de estado:
        # - Usuário logado numa UA: usa a UA do próprio usuário (ua_explicita=None).
        # - Usuário logado numa UO: o front envia unidade_administrativa_id; aqui
        #   validamos que a UA pertence ao escopo do usuário antes de usá-la.
        ua_explicita, erro_ua = self._resolver_ua_destino_importacao(request)
        if erro_ua is not None:
            return erro_ua

        # UA efetivamente usada para os bens (explícita, quando informada; senão
        # a do usuário). Usada aqui para checar conciliação na UA correta.
        ua_destino = ua_explicita or getattr(request.user, "unidade_administrativa", None)

        bloqueio_conciliacao = self._bloquear_importacao_se_conciliacao_em_aberto(ua_destino)
        if bloqueio_conciliacao is not None:
            return bloqueio_conciliacao

        # Detecta o formato a partir da extensão validada pelo serializer
        _, ext = os.path.splitext((arquivo.name or "").lower())
        formato = _EXTENSAO_PARA_FORMATO[ext]

        dataset, erro_leitura = self._ler_dataset_da_importacao(arquivo, formato)
        if erro_leitura is not None:
            return erro_leitura

        # Executa a importação via BemPatrimonialAPIResource: herda todas as
        # validações do resource do Admin, mas aplica a aprovação diferenciada
        # por perfil (Gestor incorpora direto; Operador aguarda aprovação) e a
        # UA de destino escolhida quando o usuário opera no nível de UO.
        resource = BemPatrimonialAPIResource(
            request=request,
            unidade_administrativa=ua_explicita,
        )

        try:
            with audit_as(request.user):
                result = resource.import_data(
                    dataset,
                    dry_run=False,
                    raise_errors=False,
                    use_transactions=True,
                )
        except DjangoValidationError as exc:
            return self._tratar_erro_validacao_importacao(exc, resource)
        except Exception as exc:
            return Response(
                {
                    "detail": "Erro inesperado durante a importação.",
                    "erro": str(exc),
                },
                status=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # Com raise_errors=False, uma ValidationError lançada por before_import
        # (ex.: usuário sem UA vinculada / UA inativa) NÃO é relançada: o
        # django-import-export a guarda em result.base_errors e retorna
        # normalmente. Sem esta verificação, a importação responderia 201 sem
        # ter salvo nenhum bem — dando falso sucesso. Detectamos e delegamos ao
        # mesmo handler que traduz o erro em 403/422.
        erro_base = self._extrair_erro_base(result)
        if erro_base is not None:
            if isinstance(erro_base, DjangoValidationError):
                return self._tratar_erro_validacao_importacao(erro_base, resource)
            return Response(
                {
                    "detail": "Erro inesperado durante a importação.",
                    "erro": str(erro_base),
                },
                status=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return self._montar_resposta_importacao(result, resource, request)

    def _bloquear_importacao_se_conciliacao_em_aberto(self, ua_destino):
        """
        Retorna uma Response 409 se existir Conciliação em aberto para a UA
        de destino da importação — a mesma UA usada para os bens importados —
        ou None quando a importação pode prosseguir. Chamado antes de
        ler/processar a planilha, para não persistir nada quando a importação
        for bloqueada.
        """
        from inventario import constants as inv_constants
        from inventario.models import ConciliacaoUA

        if ua_destino is None:
            return None

        existe_conciliacao_em_aberto = ConciliacaoUA.objects.filter(
            unidade_administrativa_id=ua_destino.id,
            status=inv_constants.CONCILIACAO_EM_ABERTO,
        ).exists()
        if not existe_conciliacao_em_aberto:
            return None

        return Response(
            {"detail": "Importação não realizada: existe Conciliação em aberto."},
            status=http_status.HTTP_409_CONFLICT,
        )

    def _ler_dataset_da_importacao(self, arquivo, formato: str):
        """
        Lê a planilha enviada e retorna (dataset, None) em caso de sucesso,
        ou (None, Response) com o erro 422 apropriado.
        """
        try:
            dataset = self._ler_planilha(arquivo, formato)
        except Exception as exc:
            return None, Response(
                {
                    "detail": "Não foi possível ler a planilha.",
                    "erro": str(exc),
                },
                status=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        if len(dataset) == 0:
            return None, Response(
                {"detail": "A planilha está vazia ou não contém linhas de dados."},
                status=http_status.HTTP_422_UNPROCESSABLE_ENTITY,
            )

        return dataset, None

    @staticmethod
    def _erro_da_entrada(err):
        """Extrai a exceção de uma entrada de erro do django-import-export."""
        return getattr(err, "error", err)

    def _primeiro_erro_em(self, entradas):
        """Primeira exceção não nula de uma lista de entradas de erro, ou None."""
        for err in entradas or []:
            exc = self._erro_da_entrada(err)
            if exc is not None:
                return exc
        return None

    def _erros_por_linha_do_result(self, result):
        """Entradas de erro de todas as linhas (row_errors), achatadas."""
        if not (hasattr(result, "has_errors") and result.has_errors()):
            return []
        row_errors = getattr(result, "row_errors", None)
        if not callable(row_errors):
            return []
        return [err for _linha, errors in result.row_errors() for err in errors]

    def _extrair_erro_base(self, result):
        """
        Retorna a exceção acumulada em result.base_errors pelo import_data
        quando before_import falha com raise_errors=False, ou None se não houver.

        A estrutura de erros do django-import-export varia entre versões
        (result.base_errors é uma lista de Error, cada um com .error contendo a
        exceção original), então lemos de forma defensiva. Também consideramos
        row_errors() como fallback, cobrindo erros ocorridos por linha.
        """
        return self._primeiro_erro_em(getattr(result, "base_errors", None)) or self._primeiro_erro_em(
            self._erros_por_linha_do_result(result)
        )

    def _tratar_erro_validacao_importacao(
        self, exc: DjangoValidationError, resource: "BemPatrimonialAPIResource"
    ) -> Response:
        """
        Traduz o ValidationError lançado pelo before_import em 403 (erro de
        permissão — usuário sem UA ou UA inativa) ou 422 (erro de validação
        da planilha: cabeçalho, duplicidade, campos inválidos).
        """
        mensagem = exc.message if hasattr(exc, "message") and isinstance(exc.message, str) else "; ".join(exc.messages)

        eh_erro_permissao = "Unidade Administrativa" in mensagem or "inativa" in mensagem
        if eh_erro_permissao:
            return Response({"detail": mensagem}, status=http_status.HTTP_403_FORBIDDEN)

        erros = resource._erros_por_linha or []
        payload: dict = {"detail": mensagem}
        if erros:
            payload["erros_por_linha"] = erros
        return Response(payload, status=http_status.HTTP_422_UNPROCESSABLE_ENTITY)

    def _ler_planilha(self, arquivo, formato: str) -> tablib.Dataset:
        """Lê o arquivo enviado e retorna um tablib.Dataset."""
        conteudo = arquivo.read()

        if formato == "csv":
            # tablib espera string para CSV; tenta UTF-8 e cai em latin-1
            try:
                texto = conteudo.decode("utf-8")
            except UnicodeDecodeError:
                texto = conteudo.decode("latin-1")
            return tablib.Dataset().load(texto, headers=True)

        # xlsx / xls: tablib aceita bytes diretamente
        return tablib.Dataset().load(conteudo, headers=True)

    def _resolver_ua_destino_importacao(self, request):
        """
        Resolve a Unidade Administrativa de destino da importação.

        Retorna uma tupla (ua_explicita, erro_response):
        - (None, None): nenhuma UA explícita informada — o resource usará a UA
          do usuário autenticado (fluxo de quem está logado numa UA). Se o
          usuário não tiver UA, a validação do resource devolverá 403.
        - (ua, None): UA explícita válida e dentro do escopo do usuário.
        - (None, Response): UA informada é inválida ou fora do escopo; a
          Response (400/403) já está pronta para ser retornada.

        A UA é aceita no campo `unidade_administrativa_id` do multipart. Só é
        exigida/validada quando enviada; o front a envia quando o usuário está
        logado numa UO e precisa escolher a UA de destino.
        """
        ua_id_raw = request.data.get("unidade_administrativa_id")

        if ua_id_raw in (None, "", "null"):
            return None, None

        try:
            ua_id = int(ua_id_raw)
        except (TypeError, ValueError):
            return None, Response(
                {"detail": "Unidade Administrativa inválida."},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        # Valida que a UA informada é uma das UAs em que o usuário pode
        # importar — a MESMA regra que popula o seletor no frontend
        # (get_opcoes_escopo), cobrindo superuser, gestor e operador.
        ua = uas_acessiveis_para_importacao(request.user).filter(id=ua_id).first()
        if ua is None:
            return None, Response(
                {"detail": "A Unidade Administrativa selecionada não está disponível para o seu usuário."},
                status=http_status.HTTP_403_FORBIDDEN,
            )

        return ua, None

    def _montar_resposta_importacao(self, result, resource: BemPatrimonialAPIResource, request) -> Response:
        """
        Constrói o payload de resposta para o caso de sucesso (201).

        Com a regra tudo-ou-nada, qualquer erro de planilha é capturado no
        before_import (ValidationError) e tratado em importar() como 422 antes
        de chegar aqui. Este método cobre exclusivamente o caminho feliz.

        A mensagem (`detail`) reflete o fluxo aplicado conforme o perfil de
        quem importou:
        - Gestor de Patrimônio/superusuário: bens já disponíveis na listagem.
        - Operador de Inventário: bens aguardando aprovação do Gestor.
        O flag `aprovacao_automatica` permite ao frontend tratar/exibir o
        resultado sem reimplementar a regra de perfil.
        """
        totais = result.totals
        criados = totais.get("new", 0)
        total_linhas = totais.get("new", 0) + totais.get("skip", 0) + totais.get("invalid", 0) + totais.get("error", 0)

        user = getattr(request, "user", None)
        aprovacao_automatica = bool(
            getattr(user, "is_gestor_patrimonio", False) or getattr(user, "is_superuser", False)
        )

        if aprovacao_automatica:
            detail = f"{criados} bem(ns) importado(s) e disponível(is) " "na listagem da Unidade Administrativa."
        else:
            detail = f"{criados} bem(ns) importado(s) com sucesso e " "aguardando aprovação do Gestor de Patrimônio."

        return Response(
            {
                "detail": detail,
                "importados": criados,
                "ignorados_com_erro": 0,
                "total_linhas": total_linhas,
                "aprovacao_automatica": aprovacao_automatica,
            },
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get"], url_path="historico")
    def historico(self, request, pk=None):
        bem = self.get_object()

        from django.contrib.contenttypes.models import ContentType

        from dados_comuns.models import HistoricoGeral

        ct = ContentType.objects.get_for_model(BemPatrimonial)

        historicos = (
            HistoricoGeral.objects.filter(content_type=ct, object_id=str(bem.pk))
            .select_related("alterado_por")
            .order_by("-alterado_em")
        )

        agrupado = defaultdict(list)

        for h in historicos:
            chave = (
                h.alterado_em.replace(microsecond=0),
                h.alterado_por_id,
            )
            agrupado[chave].append(h)

        resposta = []

        for (data, usuario_id), itens in agrupado.items():
            resposta.append(
                {
                    "alterado_em": data,
                    "alterado_por": usuario_id,
                    "alterado_por_nome": (itens[0].alterado_por.nome if itens[0].alterado_por else None),
                    "acoes": [
                        {
                            "campo": i.campo,
                            "valor_antigo": i.valor_antigo,
                            "valor_novo": i.valor_novo,
                            "justificativa": i.justificativa,
                        }
                        for i in itens
                    ],
                }
            )

        resposta_ordenada = sorted(resposta, key=lambda x: x["alterado_em"], reverse=True)

        serializer = HistoricoGrupoSerializer(resposta_ordenada, many=True)
        return Response(serializer.data)
