import logging
import re
from decimal import Decimal, InvalidOperation

from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.admin import GenericTabularInline
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Cast, Concat, Length, LPad
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from import_export import resources
from import_export.admin import ImportExportModelAdmin
from import_export.formats.base_formats import CSV, HTML, XLS, XLSX
from import_export.widgets import DecimalWidget
from rangefilter.filters import DateRangeFilter

from bem_patrimonial import constants
from bem_patrimonial.admins.actions.extracao_numeros import (
    aplicar_extracao_numero,
    simular_extracao_numero,
)
from bem_patrimonial.admins.filters.baixados_periodo_filter import (
    BaixadosMaisDeUmPeriodoFilter,
    BuscaGeralTodasUOsFilter,
    StatusBemPatrimonialFilter,
)
from bem_patrimonial.admins.filters.bem_patrimonial_filters import SemNumeroFilter
from bem_patrimonial.admins.forms.bem_patrimonial_form import BemPatrimonialAdminForm
from bem_patrimonial.formats import PDFFormat
from bem_patrimonial.models import (
    BaixaFisicaBensItem,
    BemPatrimonial,
    StatusBemPatrimonial,
)
from dados_comuns.admin_mixins import UnsavedChangesAdminMixin
from dados_comuns.escopo import (
    filtrar_queryset_bem_por_escopo_com_transferencia,
    filtrar_queryset_por_escopo,
    filtrar_ua_origem_por_escopo,
    obter_unidade_orcamentaria_id_do_usuario,
    uas_acessiveis_para_importacao,
    usuario_e_super_admin,
    validar_objeto_no_escopo,
)
from dados_comuns.models import HistoricoGeral, UnidadeAdministrativa

HTML_END_FORM_CONTAINER = "</div><!-- END form-container -->"
HTML_END_FORM = "</form>"
logger = logging.getLogger(__name__)


class ImportacaoBemRejeitada(ValidationError):
    """Rejeição esperada, com mensagem que pode ser exibida ao usuário."""


@admin.action(description="Aprovar bens selecionados")
def aprovar_bens(_, request, queryset):
    if not request.user.is_gestor_patrimonio:
        messages.error(
            request,
            "Você não tem permissão para executar esta ação. Restrito ao grupo GESTOR_PATRIMONIO.",
        )
        return

    bens_aguardando = queryset.filter(status=constants.AGUARDANDO_APROVACAO)
    count_aguardando = bens_aguardando.count()
    count_outros = queryset.exclude(status=constants.AGUARDANDO_APROVACAO).count()

    if count_aguardando == 0:
        messages.warning(
            request,
            "Nenhum bem selecionado está com status 'Aguardando aprovação'.",
        )
        return

    try:
        with transaction.atomic():
            for bem in bens_aguardando:
                bem.status = constants.APROVADO
                bem.save(update_fields=["status", "atualizado_em"])

                StatusBemPatrimonial.objects.create(
                    bem_patrimonial=bem,
                    status=constants.APROVADO,
                    atualizado_por=request.user,
                    observacao="Aprovado em lote pelo gestor",
                )

        messages.success(
            request,
            f"{count_aguardando} bem(ns) aprovado(s) com sucesso.",
        )

        if count_outros > 0:
            messages.warning(
                request,
                f"{count_outros} bem(ns) não pôde(ram) ser aprovado(s) pois não estava(m) com status 'Aguardando aprovação'.",  # noqa E501
            )

    except Exception as e:
        messages.error(
            request,
            f"Erro ao aprovar bens: {str(e)}",
        )


@admin.action(description="Reprovar bens selecionados")
def reprovar_bens(_, request, queryset):
    if not request.user.is_gestor_patrimonio:
        messages.error(
            request,
            "Você não tem permissão para executar esta ação. Restrito ao grupo GESTOR_PATRIMONIO.",
        )
        return

    bens_aguardando = queryset.filter(status=constants.AGUARDANDO_APROVACAO)
    count_aguardando = bens_aguardando.count()
    count_outros = queryset.exclude(status=constants.AGUARDANDO_APROVACAO).count()

    if count_aguardando == 0:
        messages.warning(
            request,
            "Nenhum bem selecionado está com status 'Aguardando aprovação'.",
        )
        return

    try:
        with transaction.atomic():
            for bem in bens_aguardando:
                bem.status = constants.NAO_APROVADO
                bem.save(update_fields=["status", "atualizado_em"])

                StatusBemPatrimonial.objects.create(
                    bem_patrimonial=bem,
                    status=constants.NAO_APROVADO,
                    atualizado_por=request.user,
                    observacao="Reprovado em lote pelo gestor",
                )

        messages.success(
            request,
            f"{count_aguardando} bem(ns) reprovado(s) com sucesso.",
        )

        if count_outros > 0:
            messages.warning(
                request,
                f"{count_outros} bem(ns) não pôde(ram) ser reprovado(s) pois não estava(m) com status 'Aguardando aprovação'.",  # noqa E501
            )

    except Exception as e:
        messages.error(
            request,
            f"Erro ao reprovar bens: {str(e)}",
        )


class StatusBemPatrimonialInline(admin.TabularInline):
    model = StatusBemPatrimonial
    extra = 0
    readonly_fields = ("atualizado_por", "atualizado_em")


class HistoricoGeralInline(GenericTabularInline):
    model = HistoricoGeral
    extra = 0
    can_delete = False
    readonly_fields = (
        "campo",
        "valor_antigo",
        "valor_novo",
        "justificativa",
        "alterado_por",
        "alterado_em",
    )
    fields = (
        "campo",
        "valor_antigo",
        "valor_novo",
        "justificativa",
        "alterado_por",
        "alterado_em",
    )
    ordering = ("-alterado_em",)
    template = "admin/bem_patrimonial/edit_inline/tabular-historico.html"

    def has_view_or_change_permission(self, request, obj=None):
        return True

    def has_add_permission(self, request, obj=None):
        return False


# ---------------------------------------------------------------------------
# Colunas aceitas na planilha de importação (Ponto 1)
# ---------------------------------------------------------------------------

COLUNAS_MODELO = (
    "numero_patrimonial",
    "nome",
    "descricao",
    "valor_unitario",
    "marca",
    "modelo",
)

TAMANHO_NUMERO_PATROMONIAL = 13
_RE_NAO_DIGITO = re.compile(r"\D")


class BemPatrimonialResource(resources.ModelResource):
    """
    Resource usado pelo django-import-export no Django Admin.

    Comportamento aplicado na importação:
    - Aceita apenas planilhas com exatamente as 6 colunas do modelo.
    - Valida o arquivo INTEIRO antes de salvar qualquer bem (tudo ou nada).
    - Se houver qualquer erro, rejeita toda a carga sem salvar nada.
    - Todos os bens importados entram com status Aguardando Aprovação.
    - A Unidade Administrativa usada é sempre a do usuário logado.
    - marca e modelo em branco são normalizados para "-".
    - Retorno de erros padronizado: {linha, numero_patrimonial, campo, mensagem}.
    """

    # Campo com widget DecimalWidget explícito para aceitar vírgula como separador decimal.
    # A normalização vírgula→ponto é feita no before_import_row antes de chegar aqui.
    valor_unitario = resources.Field(
        column_name="valor_unitario",
        attribute="valor_unitario",
        widget=DecimalWidget(),
    )

    class Meta:
        model = BemPatrimonial
        fields = (
            "numero_patrimonial",
            "nome",
            "descricao",
            "valor_unitario",
            "marca",
            "modelo",
        )
        export_order = fields
        # "id" como import_id_fields faz o pipeline de hidratação funcionar corretamente,
        # enquanto get_instance retornando None garante que sempre será criado um novo registro.
        import_id_fields = ["id"]
        skip_unchanged = False
        report_skipped = False

    def __init__(self, *args, **kwargs):
        self.request = kwargs.pop("request", None)
        super().__init__(*args, **kwargs)
        self._erros_por_linha: list[dict] = []
        self._mensagens_exibidas = False
        self._bloquear_linhas_por_erro = False

    # ------------------------------------------------------------------
    # Helpers internos
    # ------------------------------------------------------------------

    def _normalizar_valor(self, value) -> str:
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _agrupamento_milhar_valido(parte: str, separador: str) -> bool:
        """Valida agrupamento de milhar: 1 a 3 dígitos e grupos seguintes de 3."""
        grupos = parte.split(separador)
        if len(grupos) < 2:
            return False
        if not grupos[0].isdigit() or not 1 <= len(grupos[0]) <= 3:
            return False
        return all(len(grupo) == 3 and grupo.isdigit() for grupo in grupos[1:])

    def _normalizar_valor_com_ambos_separadores(self, texto: str, sinal: str) -> str | None:
        separador_decimal = "," if texto.rfind(",") > texto.rfind(".") else "."
        separador_milhar = "." if separador_decimal == "," else ","
        if texto.count(separador_decimal) != 1:
            return None
        inteiro, decimal = texto.rsplit(separador_decimal, 1)
        if not decimal.isdigit():
            return None
        if not inteiro.isdigit() and not self._agrupamento_milhar_valido(inteiro, separador_milhar):
            return None
        return f"{sinal}{inteiro.replace(separador_milhar, '')}.{decimal}"

    @staticmethod
    def _normalizar_valor_com_virgula(texto: str, sinal: str) -> str | None:
        if texto.count(",") != 1:
            return None
        inteiro, decimal = texto.split(",")
        if not inteiro.isdigit() or not decimal.isdigit():
            return None
        return f"{sinal}{inteiro}.{decimal}"

    def _normalizar_valor_com_ponto(self, texto: str, sinal: str) -> str | None:
        if self._agrupamento_milhar_valido(texto, "."):
            return f"{sinal}{texto.replace('.', '')}"
        if texto.count(".") != 1:
            return None
        inteiro, decimal = texto.split(".")
        if not inteiro.isdigit() or not decimal.isdigit():
            return None
        return f"{sinal}{texto}"

    def _normalizar_valor_unitario(self, raw) -> str | None:
        """
        Normaliza o valor unitário para string decimal com ponto.

        - Valores numéricos da planilha (int, float, Decimal) preservam o ponto
          decimal: 350.01 -> "350.01".
        - Textos no padrão brasileiro com vírgula decimal e ponto de milhar:
          "350,01" -> "350.01"; "10.349,23" -> "10349.23";
          "299.445.545,99" -> "299445545.99".
        - Textos com ponto decimal, sem vírgula: "639.10" -> "639.10";
          "20.00" -> "20.00".
        - Textos com milhar em vírgula e decimal em ponto: "1,234.56" -> "1234.56".
        - Retorna "" para valor vazio e None para formato inválido.
        """
        if raw is None:
            return ""
        if isinstance(raw, (int, float, Decimal)):
            return str(raw).strip()
        texto = self._normalizar_valor(raw)
        if not texto:
            return ""
        sinal = ""
        if texto[0] in "+-":
            sinal, texto = texto[0], texto[1:]
        if "," in texto and "." in texto:
            return self._normalizar_valor_com_ambos_separadores(texto, sinal)
        if "," in texto:
            return self._normalizar_valor_com_virgula(texto, sinal)
        if "." in texto:
            return self._normalizar_valor_com_ponto(texto, sinal)
        return f"{sinal}{texto}" if texto.isdigit() else None

    def _normalizar_numero_patrimonial(self, raw):
        """
        Normaliza o número patrimonial para o formato atual quando possível.

        - Vazio (None, "", só espaços) -> (None, True, False): sem numeração.
        - Contém letras, sem dígitos ou com mais de 13 dígitos ->
          formato anterior, preserva valor stripped.
        - Caso contrário completa com zeros à esquerda até 13 e aplica
          máscara padrão NNN.NNNNNNNNN-D.
        Retorna (numero_normalizado_ou_None, sem_numeracao, formato_antigo).
        """
        valor = self._numero_para_texto(raw)
        if not valor:
            resultado = (None, True, False)
        elif self._eh_formato_anterior(valor):
            resultado = (valor, False, True)
        else:
            digitos = _RE_NAO_DIGITO.sub("", valor).zfill(TAMANHO_NUMERO_PATROMONIAL)
            resultado = (self._aplicar_mascara_padrao(digitos), False, False)
        return resultado

    def _numero_para_texto(self, raw) -> str:
        """Converte int/float da planilha para texto sem perder dígitos."""
        if isinstance(raw, bool):
            return self._normalizar_valor(raw)
        if isinstance(raw, float) and raw.is_integer():
            return str(int(raw))
        if isinstance(raw, int):
            return str(raw)
        return self._normalizar_valor(raw)

    def _eh_formato_anterior(self, valor: str) -> bool:
        """True quando o valor não pode ser padronizado para o formato atual."""
        if any(ch.isalpha() for ch in valor):
            return True
        digitos = _RE_NAO_DIGITO.sub("", valor)
        return not digitos or len(digitos) > TAMANHO_NUMERO_PATROMONIAL

    def _aplicar_mascara_padrao(self, digitos_13: str) -> str:
        """Aplica a máscara NNN.NNNNNNNNN-D em 13 dígitos."""
        return f"{digitos_13[:3]}.{digitos_13[3:12]}-{digitos_13[12]}"

    def _linha_completamente_vazia(self, row) -> bool:
        """
        True quando TODAS as células da linha estão em branco (None, vazio ou
        só espaços). Linhas assim são descartadas silenciosamente na
        importação; linhas parcialmente preenchidas NÃO entram aqui e seguem
        para a validação normal (podendo gerar erro por campo obrigatório).
        """
        return all(self._normalizar_valor(row.get(coluna)) == "" for coluna in COLUNAS_MODELO)

    def _remover_linhas_vazias(self, dataset):
        """
        Remove do dataset (in place) as linhas 100% vazias, para que a
        importação processe apenas as linhas preenchidas. Retorna a quantidade
        de linhas removidas. Percorre de trás para frente para não invalidar os
        índices durante a remoção.

        Preserva, em self._numeros_linha_originais, o número ORIGINAL de cada
        linha remanescente (1-based, na ordem em que ficaram no dataset), para
        que os erros reportem a linha correta da planilha mesmo quando há linhas
        vazias removidas no meio do arquivo.
        """
        linhas = dataset.dict
        # Números originais (1-based) das linhas que NÃO são vazias, em ordem.
        self._numeros_linha_originais = [
            idx for idx, row in enumerate(linhas, start=1) if not self._linha_completamente_vazia(row)
        ]

        removidas = 0
        for idx in range(len(linhas) - 1, -1, -1):
            if self._linha_completamente_vazia(linhas[idx]):
                del dataset[idx]
                removidas += 1
        return removidas

    def _numero_linha_original(self, idx_atual: int) -> int:
        """
        Traduz o índice 1-based dentro do dataset já filtrado para o número da
        linha original da planilha. Se o mapa não estiver disponível (ex.: nenhum
        remoção ocorreu), retorna o próprio índice.
        """
        mapa = getattr(self, "_numeros_linha_originais", None)
        if mapa and 1 <= idx_atual <= len(mapa):
            return int(mapa[idx_atual - 1])
        return idx_atual

    def _registrar_erro(self, linha: int, numero_patrimonial: str, campo: str, mensagem: str):
        """Registra erro padronizado: {linha, numero_patrimonial, campo, mensagem}"""
        self._erros_por_linha.append(
            {
                "linha": linha,
                "numero_patrimonial": numero_patrimonial or "-",
                "campo": campo,
                "mensagem": mensagem,
            }
        )

    def _parse_valor_unitario(self, raw, linha: int, numero_patrimonial: str):
        """Converte valor para Decimal usando a mesma normalização da gravação.

        Registra erro e retorna None se inválido.
        """
        normalizado = self._normalizar_valor_unitario(raw)
        if normalizado == "":
            self._registrar_erro(linha, numero_patrimonial, "valor_unitario", "Campo obrigatório.")
            return None
        try:
            if normalizado is None:
                raise InvalidOperation
            valor = Decimal(normalizado)
            if not valor.is_finite():
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            self._registrar_erro(
                linha, numero_patrimonial, "valor_unitario", "Valor inválido. Use o formato 0,00 ou 0.000,00."
            )
            return None
        if valor < 0:
            self._registrar_erro(linha, numero_patrimonial, "valor_unitario", "O valor unitário não pode ser negativo.")
            return None
        return valor

    # ------------------------------------------------------------------
    # Validação completa do dataset — tudo ou nada (Ponto 2 e 3)
    # ------------------------------------------------------------------

    def _validar_cabecalho(self, dataset):
        """Verifica se as colunas correspondem exatamente ao modelo."""
        headers = {str(h).strip().lower() for h in (dataset.headers or [])}
        esperados = set(COLUNAS_MODELO)
        faltando = esperados - headers
        extras = headers - esperados
        if faltando or extras:
            partes = []
            if faltando:
                partes.append(f"colunas faltando: {', '.join(sorted(faltando))}")
            if extras:
                partes.append(f"colunas não esperadas: {', '.join(sorted(extras))}")
            return f"Cabeçalho inválido — {'; '.join(partes)}. Use o modelo oficial."
        return None

    def _validar_campos_obrigatorios(self, idx, numero_patrimonial, row):
        """Valida campos obrigatórios de texto de uma linha.

        marca e modelo NÃO são validados aqui — valores vazios são normalizados
        para "-" no before_import_row (regra de negócio definida na história).
        """
        msg = "Campo obrigatório."
        for campo in ("nome", "descricao"):
            if not self._normalizar_valor(row.get(campo)):
                self._registrar_erro(idx, numero_patrimonial, campo, msg)

    def _numeros_equivalentes_cadastrados(self, numeros):
        if not numeros:
            return set()

        digitos = models.Func(
            "numero_patrimonial",
            models.Value("[^0-9]"),
            models.Value(""),
            models.Value("g"),
            function="REGEXP_REPLACE",
            output_field=models.CharField(),
        )
        # Compare a carga inteira de uma vez, sem ler ou regravar os bens cadastrados.
        return set(
            BemPatrimonial.objects.filter(numero_patrimonial__regex=r"^[0-9.[:space:]-]+$")
            .alias(digitos=digitos, tamanho=Length("digitos"))
            .filter(tamanho__range=(1, TAMANHO_NUMERO_PATROMONIAL))
            .annotate(chave=LPad("digitos", TAMANHO_NUMERO_PATROMONIAL, models.Value("0")))
            .filter(chave__in=numeros)
            .values_list("chave", flat=True)
        )

    def _validar_numero_patrimonial(self, idx, numero_normalizado, numeros_vistos, numeros_cadastrados):
        """Valida duplicidade do número patrimonial no arquivo e no banco.

        A comparação considera o valor já normalizado (máscara padrão),
        de modo que "10538588879" e "001.053858887-9" são a mesma chave.
        """
        normalizado, _, formato_antigo = numero_normalizado
        if not normalizado:
            return

        numero_key = normalizado.lower()
        linha_anterior = numeros_vistos.get(numero_key)

        if linha_anterior:
            self._registrar_erro(
                idx,
                normalizado,
                "numero_patrimonial",
                f"Número patrimonial duplicado no arquivo. Primeira ocorrência na linha {linha_anterior}.",
            )
            return

        numeros_vistos[numero_key] = idx

        if formato_antigo:
            ja_cadastrado = BemPatrimonial.objects.filter(numero_patrimonial__iexact=normalizado).exists()
        else:
            ja_cadastrado = _RE_NAO_DIGITO.sub("", normalizado) in numeros_cadastrados
        if ja_cadastrado:
            self._registrar_erro(idx, normalizado, "numero_patrimonial", "Número patrimonial já cadastrado no sistema.")

    def _validar_dataset_completo(self, dataset):
        """
        Valida TODAS as linhas antes de salvar qualquer uma.
        Implementa tudo-ou-nada: acumula todos os erros e retorna a lista.
        """
        self._erros_por_linha = []
        numeros_vistos: dict[str, int] = {}

        linhas = [(row, self._normalizar_numero_patrimonial(row.get("numero_patrimonial"))) for row in dataset.dict]
        numeros_cadastrados = self._numeros_equivalentes_cadastrados(
            {
                _RE_NAO_DIGITO.sub("", numero)
                for _, (numero, _sem_numeracao, formato_antigo) in linhas
                if numero and not formato_antigo
            }
        )

        for idx, (row, numero_normalizado) in enumerate(linhas, start=1):
            linha_original = self._numero_linha_original(idx)
            normalizado = numero_normalizado[0]
            numero_para_erro = normalizado if normalizado is not None else ""

            self._validar_campos_obrigatorios(linha_original, numero_para_erro, row)
            self._parse_valor_unitario(row.get("valor_unitario"), linha_original, numero_para_erro)
            self._validar_numero_patrimonial(linha_original, numero_normalizado, numeros_vistos, numeros_cadastrados)

        return self._erros_por_linha

    # ------------------------------------------------------------------
    # Hooks do django-import-export
    # ------------------------------------------------------------------

    def _ua_para_importacao(self):
        """
        Unidade Administrativa de destino dos bens importados.

        No resource base (usado pelo Django Admin) é sempre a UA do usuário
        autenticado. Subclasses (ex.: o resource da API) podem sobrescrever
        para suportar uma UA escolhida explicitamente.
        """
        return getattr(self.request.user, "unidade_administrativa", None)

    def before_import(self, dataset, *args, **kwargs):
        """
        Valida contexto do usuário e o dataset completo antes de processar qualquer linha.
        Tudo ou nada: qualquer erro rejeita a carga inteira.
        """
        self._erros_por_linha = []
        self._mensagens_exibidas = False
        self._bloquear_linhas_por_erro = False

        if not self.request:
            return

        ua_usuario = self._ua_ou_erro_importacao()
        self._bloquear_por_conciliacao(ua_usuario)
        self._preparar_dataset(dataset)

        erros = self._validar_dataset_completo(dataset)
        if erros:
            self._bloquear_linhas_por_erro = True
            self._rejeitar_erros_dataset(erros)

    def _falhar_importacao(self, mensagem: str, *, code=None):
        """Marca as linhas como bloqueadas e rejeita a importação."""
        self._bloquear_linhas_por_erro = True
        raise ImportacaoBemRejeitada(mensagem, code=code)

    def _ua_ou_erro_importacao(self):
        """UA de destino ou ValidationError quando o usuário não pode importar."""
        ua_usuario = self._ua_para_importacao()
        if not ua_usuario:
            self._falhar_importacao(
                "Não é possível importar bens: seu usuário não possui uma "
                "Unidade Administrativa vinculada. "
                "Entre em contato com o gestor de patrimônio."
            )
        if not ua_usuario.is_ativa:
            self._falhar_importacao(
                f"Não é possível importar bens: sua Unidade Administrativa "
                f"'{ua_usuario.nome}' está inativa. "
                "Entre em contato com o gestor de patrimônio."
            )
        return ua_usuario

    def _bloquear_por_conciliacao(self, ua_usuario):
        """Rejeita quando existe conciliação em aberto para a UA de destino."""
        from inventario import constants as inv_constants
        from inventario.models import ConciliacaoUA

        if ConciliacaoUA.objects.filter(
            unidade_administrativa_id=ua_usuario.id,
            status=inv_constants.CONCILIACAO_EM_ABERTO,
        ).exists():
            if self.request:
                messages.error(
                    self.request,
                    "Importação não realizada: existe Conciliação em aberto.",
                )
            self._falhar_importacao(
                "Importação não realizada: existe Conciliação em aberto.",
                code="mensagem_exibida",
            )

    def _preparar_dataset(self, dataset):
        """Checa cabeçalho e remove linhas vazias, ou rejeita planilha vazia."""
        if len(dataset) == 0:
            self._falhar_importacao("A planilha está vazia ou não contém linhas de dados.")

        erro_cabecalho = self._validar_cabecalho(dataset)
        if erro_cabecalho:
            self._falhar_importacao(erro_cabecalho)

        # Descarta linhas 100% vazias antes de validar/importar: apenas as
        # linhas preenchidas seguem adiante. Linhas parcialmente preenchidas
        # permanecem e são validadas normalmente (campo obrigatório em branco
        # continua sendo erro).
        self._remover_linhas_vazias(dataset)

        # Após remover as linhas vazias, a planilha pode ter ficado sem nenhuma
        # linha de dados — trata como planilha vazia.
        if len(dataset) == 0:
            self._falhar_importacao("A planilha está vazia ou não contém linhas de dados.")

    def _rejeitar_erros_dataset(self, erros):
        """Exibe os erros padronizados e rejeita a carga inteira."""
        if self.request:
            qtd = len(erros)
            messages.error(self.request, f"Importação rejeitada: {qtd} linha(s) com erro. Nenhum bem foi importado.")
            for erro in erros[:20]:
                messages.warning(
                    self.request,
                    f"Linha {erro['linha']} | {erro['numero_patrimonial']} | {erro['campo']}: {erro['mensagem']}",
                )
            if qtd > 20:
                messages.warning(self.request, f"Existem mais {qtd - 20} linha(s) com erro além das listadas acima.")
        raise ImportacaoBemRejeitada(
            f"Importação rejeitada: {len(erros)} linha(s) com erro. Corrija o arquivo e tente novamente.",
            code="mensagem_exibida",
        )

    def before_import_row(self, row, row_number=None, **kwargs):
        """Força status, limpa ID, normaliza marca/modelo e valor_unitario."""
        if getattr(self, "_bloquear_linhas_por_erro", False):
            raise ImportacaoBemRejeitada(
                "Importação rejeitada: corrija o arquivo e tente novamente.",
                code="mensagem_exibida",
            )
        # Remove colunas que não fazem parte do modelo de importação para
        # evitar que o django-import-export tente mapeá-las (ex: id, status
        # presentes em planilhas exportadas pelo próprio sistema).
        colunas_extras = [header for header in row.keys() if header.lower() not in COLUNAS_MODELO]
        for header in colunas_extras:
            del row[header]

        # Ponto 4: marca e modelo vazios → "-"
        for campo in ("marca", "modelo"):
            valor = self._normalizar_valor(row.get(campo))
            row[campo] = valor if valor else "-"

        # Normaliza valor_unitario para string decimal com ponto:
        # numérico preserva o ponto; texto brasileiro troca milhar e vírgula.
        if "valor_unitario" in row:
            normalizado = self._normalizar_valor_unitario(row.get("valor_unitario"))
            if normalizado:
                row["valor_unitario"] = normalizado

    def get_instance(self, instance_loader, row):
        # Sempre retorna None para forçar criação de novo registro.
        return None

    def before_save_instance(self, instance, *args, **kwargs):
        dry_run = kwargs.get("dry_run")
        if dry_run is None and len(args) >= 2:
            dry_run = args[1]
        instance._skip_conciliacao_sync = bool(dry_run)
        instance.pk = None
        instance.id = None
        if self.request:
            if not instance.criado_por_id:
                instance.criado_por = self.request.user
            instance.unidade_administrativa = self._ua_para_importacao()
        instance.status = constants.AGUARDANDO_APROVACAO
        normalizado, sem_numeracao, formato_antigo = self._normalizar_numero_patrimonial(instance.numero_patrimonial)
        if sem_numeracao:
            instance.numero_patrimonial = None
            instance.sem_numeracao = True
            instance.numero_formato_antigo = False
            return
        instance.numero_patrimonial = normalizado
        instance.sem_numeracao = False
        instance.numero_formato_antigo = formato_antigo

    def after_import(self, dataset, result, *args, **kwargs):
        super().after_import(dataset, result, *args, **kwargs)


class BemPatrimonialAdmin(UnsavedChangesAdminMixin, ImportExportModelAdmin):
    model = BemPatrimonial
    form = BemPatrimonialAdminForm

    list_display = (
        "numero_patrimonial",
        "nome",
        "unidade_administrativa",
        "status",
    )
    search_fields = (
        "numero_patrimonial",
        "nome",
        "descricao",
        "marca",
        "modelo",
        "localizacao",
        "numero_processo",
        "unidade_administrativa__codigo",
        "unidade_administrativa__nome",
    )

    search_help_text = (
        "Pesquise por número patrimonial, nome, descrição, marca, modelo, "
        "localização, número de processo, código ou nome da Unidade Administrativa."
    )
    list_display_links = (
        "numero_patrimonial",
        "nome",
    )

    def get_resource_classes(self, *args, **kwargs):
        # Import tardio evita ciclo de importação (resources_api importa deste
        # módulo). O Admin passa a usar o mesmo resource da API, aplicando a
        # aprovação por perfil e a UA de destino escolhida.
        from bem_patrimonial.resources_api import BemPatrimonialAPIResource

        return [BemPatrimonialAPIResource]

    def get_import_form_class(self, request):
        from bem_patrimonial.admins.forms.importacao_form import (
            BemPatrimonialImportForm,
        )

        return BemPatrimonialImportForm

    def _notificar_falha_importacao(self, request, erro, linha=None):
        if isinstance(erro, ImportacaoBemRejeitada):
            if erro.code != "mensagem_exibida":
                self.message_user(request, " ".join(erro.messages), level=messages.ERROR)
            return False

        logger.error(
            "Falha inesperada na importação de bens (usuário=%s, linha=%s).",
            request.user.pk,
            linha,
            exc_info=(type(erro), erro, erro.__traceback__),
        )
        return True

    def _notificar_erro_inesperado_importacao(self, request):
        self.message_user(
            request,
            "Não foi possível concluir a importação. Tente novamente. Se o problema persistir, contate o suporte.",
            level=messages.ERROR,
        )

    def import_action(self, request, *args, **kwargs):
        try:
            resposta = super().import_action(request, *args, **kwargs)
        except PermissionDenied:
            raise
        except Exception as erro:
            return self._retornar_para_importacao(request, erro)
        contexto = resposta.context_data
        form = contexto["form"]
        arquivo = request.FILES.get("import_file")
        # O importador anexa o erro do leitor ao campo depois de gravar o arquivo temporário.
        if getattr(arquivo, "tmp_storage_name", None) and "import_file" in form.errors:
            logger.warning("Arquivo de importação de bens não pôde ser lido (usuário=%s).", request.user.pk)
            del form.errors["import_file"]
            form.add_error(
                "import_file",
                "Não foi possível ler o arquivo. Confira o formato selecionado e tente novamente.",
            )
        result = contexto.get("result")
        if result is not None and result.has_errors():
            erros = [(None, erro) for erro in result.base_errors]
            erros.extend((linha, erro) for linha, erros_linha in result.row_errors() for erro in erros_linha)
            houve_falha_inesperada = False
            for linha, erro in erros:
                if self._notificar_falha_importacao(request, erro.error, linha):
                    houve_falha_inesperada = True
            if houve_falha_inesperada:
                self._notificar_erro_inesperado_importacao(request)
            # O template padrão inclui exceções e traceback quando recebe o resultado com erros.
            contexto.pop("result")
        return resposta

    def process_import(self, request, *args, **kwargs):
        try:
            return super().process_import(request, *args, **kwargs)
        except PermissionDenied:
            raise
        except Exception as erro:
            return self._retornar_para_importacao(request, erro)

    def _retornar_para_importacao(self, request, erro):
        if self._notificar_falha_importacao(request, erro):
            self._notificar_erro_inesperado_importacao(request)
        return HttpResponseRedirect(reverse("admin:bem_patrimonial_bempatrimonial_import"))

    def get_confirm_form_class(self, request):
        from bem_patrimonial.admins.forms.importacao_form import (
            BemPatrimonialConfirmImportForm,
        )

        return BemPatrimonialConfirmImportForm

    def get_import_form_kwargs(self, request):
        # Repassa o usuário ao formulário de importação (1ª etapa), para montar o
        # queryset de UAs disponíveis e decidir se o campo é exibido/obrigatório.
        kwargs = super().get_import_form_kwargs(request)
        kwargs["user"] = request.user
        return kwargs

    def get_confirm_form_initial(self, request, import_form):
        initial = super().get_confirm_form_initial(request, import_form) or {}
        # Propaga a UA escolhida na 1ª etapa para o formulário oculto da 2ª.
        if import_form is not None:
            ua = import_form.cleaned_data.get("unidade_administrativa")
            if ua is not None:
                initial["unidade_administrativa"] = getattr(ua, "id", ua)
        return initial

    def get_import_resource_kwargs(self, request, *args, **kwargs):
        kwargs_res = super().get_import_resource_kwargs(request, *args, **kwargs)
        form = kwargs.get("form")
        ua = self._extrair_ua_do_form(request, form)
        if ua is not None:
            kwargs_res["unidade_administrativa"] = ua
        return kwargs_res

    def _extrair_ua_do_form(self, request, form):
        """
        Resolve a UA escolhida a partir do formulário (1ª ou 2ª etapa),
        validando-a contra o escopo do usuário. Retorna a instância de
        UnidadeAdministrativa ou None.
        """
        if form is None or not getattr(form, "cleaned_data", None):
            return None

        valor = form.cleaned_data.get("unidade_administrativa")
        if valor is None:
            return None

        # 1ª etapa: ModelChoiceField já entrega a instância.
        if isinstance(valor, UnidadeAdministrativa):
            ua_id = valor.id
        else:
            # 2ª etapa: campo oculto entrega o id (int).
            ua_id = valor

        return uas_acessiveis_para_importacao(request.user).filter(id=ua_id).first()

    list_filter = (
        StatusBemPatrimonialFilter,
        SemNumeroFilter,
        "numero_formato_antigo",
        ("criado_em", DateRangeFilter),
        BaixadosMaisDeUmPeriodoFilter,
        BuscaGeralTodasUOsFilter,
    )

    readonly_fields = (
        "status",
        "criado_por",
        "criado_em",
    )
    actions = [
        simular_extracao_numero,
        aplicar_extracao_numero,
        aprovar_bens,
        reprovar_bens,
    ]

    class Media:
        js = ("admin/bem_patrimonial.js",)
        css = {"all": ("admin/bem_patrimonial.css", "css/hide_crud_icons.css")}

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        if not request.user.is_gestor_patrimonio:
            actions.pop("aplicar_extracao_numero", None)
            actions.pop("aprovar_bens", None)
            actions.pop("reprovar_bens", None)
        return actions

    def delete_view(self, request, object_id, extra_context=None):
        obj = self.get_object(request, object_id)

        if obj is None:
            return HttpResponseRedirect(
                reverse(f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_changelist")
            )

        if not self.has_delete_permission(request, obj=obj):
            raise PermissionDenied

        if request.method == "POST":
            with transaction.atomic():
                obj.delete()
            messages.success(request, _("Bem patrimonial apagado com sucesso."))
            return HttpResponseRedirect(
                reverse(f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_changelist")
            )

        context = {
            **self.admin_site.each_context(request),
            "object": obj,
            "opts": self.model._meta,
            "title": _("Confirmar exclusão"),
        }
        if extra_context:
            context.update(extra_context)

        return TemplateResponse(
            request,
            "admin/bem_patrimonial/bem_delete_confirm.html",
            context,
        )

    def get_list_display(self, request):
        return ("numero_patrimonial", "nome", "unidade_administrativa", "status")

    def get_readonly_fields(self, request, obj=None):
        base = ("status", "criado_por", "criado_em")

        if obj is None:
            return base

        if request.user.is_gestor_patrimonio:
            return base

        if request.user.is_operador_inventario:
            return base + (
                "unidade_administrativa",
                "numero_patrimonial",
                "numero_formato_antigo",
                "nome",
                "descricao",
                "valor_unitario",
                "marca",
                "modelo",
                "numero_processo",
                "foto",
                "justificativa",
            )

        return base + (
            "unidade_administrativa",
            "nome",
            "descricao",
            "valor_unitario",
            "marca",
            "modelo",
            "localizacao",
            "numero_processo",
            "foto",
        )

    def get_fields(self, request, obj=None):
        base = [
            "cadastro_modo",
            "status",
            "unidade_administrativa",
            ("numero_patrimonial", "numero_formato_antigo", "sem_numeracao"),
            "nome",
            "descricao",
            ("valor_unitario", "marca", "modelo"),
            ("localizacao"),
            "numero_processo",
            "observacao",
            "justificativa",
        ]

        if request.user.is_operador_inventario:
            base = [f for f in base if f != "justificativa"]

        if obj:
            base = [f for f in base if f != "cadastro_modo"]
        else:
            base = [f for f in base if f != "justificativa"]

        return base

    autocomplete_fields = ("unidade_administrativa",)
    ordering = ("-criado_em",)

    inlines = [HistoricoGeralInline]

    def _usuario_pode_editar_obj(self, user, obj):
        if user.is_superuser:
            return True
        qs = BemPatrimonial.objects.filter(pk=obj.pk)
        qs = filtrar_queryset_bem_por_escopo_com_transferencia(user, qs)
        return qs.exists()

    def has_view_permission(self, request, obj=None):
        perm = super().has_view_permission(request, obj)
        if not perm:
            return False

        if obj is None:
            return True

        if request.user.is_superuser:
            return True

        if request.user.is_gestor_patrimonio or request.user.is_operador_inventario:
            return True

        return self._usuario_pode_editar_obj(request.user, obj)

    def get_object(self, request, object_id, from_field=None):
        obj = super().get_object(request, object_id, from_field)
        if obj is not None:
            return obj

        if request.user.is_superuser or request.user.is_gestor_patrimonio or request.user.is_operador_inventario:
            base_qs = self.model._default_manager.all()
            model_field = from_field or self.model._meta.pk.attname
            try:
                return base_qs.get(**{model_field: object_id})
            except self.model.DoesNotExist:
                return None
            except (ValueError, ValidationError):
                return None

        return None

    def has_change_permission(self, request, obj=None):
        perm = super().has_change_permission(request, obj)
        if not perm:
            return False

        if obj and not self._usuario_pode_editar_obj(request.user, obj):
            return False

        if obj and getattr(obj, "excluido", False):
            return False

        if obj and obj.status in constants.STATUS_FINAIS_BEM:
            return False

        return True

    def has_delete_permission(self, request, obj=None):
        if obj is None:
            return False

        if getattr(obj, "excluido", False):
            return False

        if not request.user.is_gestor_patrimonio:
            return False

        if obj.status in constants.STATUS_FINAIS_BEM:
            return False

        if not validar_objeto_no_escopo(request.user, obj, campo_ua="unidade_administrativa"):
            return False

        return True

    def _setup_create_form_ua_field(self, self_inner, request):
        if "unidade_administrativa" not in self_inner.fields:
            return
        self_inner.fields["justificativa"].required = False
        modo = (getattr(self_inner, "data", None) or {}).get("cadastro_modo") or (
            getattr(self_inner, "initial", {}) or {}
        ).get("cadastro_modo")
        if modo == "multi" and "localizacao" in self_inner.fields:
            self_inner.fields["localizacao"].required = False
        fld = self_inner.fields["unidade_administrativa"]
        fld.required = True
        qs_ativas = UnidadeAdministrativa.objects.filter(status=UnidadeAdministrativa.ATIVA)
        fld.queryset = filtrar_ua_origem_por_escopo(request.user, qs_ativas)
        ua_user = getattr(request.user, "unidade_administrativa", None)
        if ua_user and not usuario_e_super_admin(request.user):
            fld.initial = ua_user
            fld.disabled = True

    def _validate_create_form_ua(self, cleaned_data, request):
        ua_form = cleaned_data.get("unidade_administrativa")
        if not ua_form:
            raise ValidationError({"unidade_administrativa": "Selecione a Unidade Administrativa."})
        if ua_form.status != UnidadeAdministrativa.ATIVA:
            raise ValidationError({"unidade_administrativa": "A Unidade Administrativa selecionada está inativa."})
        qs_ativas = UnidadeAdministrativa.objects.filter(status=UnidadeAdministrativa.ATIVA)
        qs_permitidas = filtrar_ua_origem_por_escopo(request.user, qs_ativas)
        if not qs_permitidas.filter(pk=ua_form.pk).exists():
            raise ValidationError(
                {"unidade_administrativa": "Você não tem permissão para usar essa Unidade Administrativa."}
            )
        ua_user = getattr(request.user, "unidade_administrativa", None)
        if ua_user and not ua_user.is_ativa:
            raise ValidationError(
                f"Não é possível criar bens patrimoniais. Sua unidade administrativa "
                f"'{ua_user.nome}' está inativa. Entre em contato com o gestor de patrimônio."
            )

    def _validate_edit_form_ua(self, cleaned, instance, user):
        if not instance or not instance.pk:
            return
        ua_original = instance.unidade_administrativa
        ua_post = cleaned.get("unidade_administrativa") or ua_original
        if ua_post != ua_original:
            raise ValidationError(
                {"unidade_administrativa": "Não é permitido alterar a Unidade Administrativa na edição."}
            )
        if not ua_post:
            raise ValidationError({"unidade_administrativa": "Unidade Administrativa é obrigatória."})

        if not user.is_operador_inventario:
            nome_original = instance.nome
            nome_post = cleaned.get("nome")

            numero_original = instance.numero_patrimonial
            numero_post = cleaned.get("numero_patrimonial")

            justificativa = cleaned.get("justificativa")

            nome_alterado = nome_post != nome_original
            numero_alterado = numero_post != numero_original

            if (nome_alterado or numero_alterado) and not justificativa:
                msg = "A justificativa é obrigatória quando o Nome ou o Número Patrimonial forem alterados."
                raise ValidationError(
                    {
                        "justificativa": msg,
                        "nome": msg,
                        "numero_patrimonial": msg,
                    }
                )

    def get_form(self, request, obj=None, **kwargs):
        base_form = super().get_form(request, obj, **kwargs)

        if obj is None:
            original_clean = base_form.clean
            admin = self

            class CreateForm(base_form):
                def __init__(self_inner, *a, **kw):
                    super().__init__(*a, **kw)
                    admin._setup_create_form_ua_field(self_inner, request)

                def clean(self_inner):
                    cleaned_data = original_clean(self_inner)
                    admin._validate_create_form_ua(cleaned_data, request)
                    return cleaned_data

            return CreateForm

        admin_ref = self

        class EditForm(base_form):
            def __init__(self_inner, *a, **kw):
                super().__init__(*a, **kw)
                if "unidade_administrativa" in self_inner.fields:
                    self_inner.fields["unidade_administrativa"].disabled = True
                    self_inner.fields["unidade_administrativa"].required = True

                if not request.user.is_operador_inventario:
                    self_inner.fields["justificativa"].required = False

            def clean(self_inner):
                cleaned = super().clean()
                admin_ref._validate_edit_form_ua(cleaned, getattr(self_inner, "instance", None), request.user)
                return cleaned

        return EditForm

    def save_model(self, request, obj, form, change):
        if change and obj.pk:
            original = BemPatrimonial.objects.get(pk=obj.pk)
            if original.status in constants.STATUS_FINAIS_BEM:
                raise ValidationError(
                    f"Este bem está com status '{original.get_status_display()}' e não pode ser editado."
                )
        if obj.id is None:
            obj.criado_por = request.user
            if not obj.status:
                obj.status = constants.AGUARDANDO_APROVACAO
        try:
            obj._justificativa = request.POST.get("justificativa") or None
            super().save_model(request, obj, form, change)
        except IntegrityError as e:
            if "numero_patrimonial" in str(e).lower():
                form.add_error(
                    "numero_patrimonial",
                    "Não foi possível salvar. O Número Patrimonial já está cadastrado no sistema.",
                )
                return
            raise

    def _anotar_baixa_data(self, queryset):
        baixa_data_sq = (
            BaixaFisicaBensItem.objects.filter(bem_id=OuterRef("pk"))
            .order_by("-baixa__data_baixa")
            .values("baixa__data_baixa")[:1]
        )
        return queryset.annotate(
            baixa_data=Subquery(baixa_data_sq),
        )

    def _deve_aplicar_filtro_padrao_baixados(self, request):
        return "baixados_mais_de_um_periodo" not in request.GET

    def _aplicar_filtro_padrao_baixados(self, queryset):
        ano_corrente = timezone.localdate().year
        ano_limite = ano_corrente - 1

        return queryset.exclude(
            status=constants.BAIXA_FISICA,
            baixa_data__year__lt=ano_limite,
        )

    def _deve_aplicar_busca_geral_todas_uos(self, request):
        return request.GET.get("busca_geral_todas_uos") == "1"

    def _get_queryset_com_auditoria(self, request, aplicar_escopo=True):
        qs = super().get_queryset(request).select_related("unidade_administrativa", "criado_por")

        if aplicar_escopo:
            qs = filtrar_queryset_bem_por_escopo_com_transferencia(request.user, qs)

        qs = self._anotar_baixa_data(qs)

        ct = ContentType.objects.get_for_model(BemPatrimonial)
        pk_as_char = Cast(OuterRef("pk"), output_field=models.CharField())

        hist_qs = HistoricoGeral.objects.filter(content_type=ct, object_id=pk_as_char).order_by("-alterado_em")

        return qs.annotate(
            audit_last_at=Subquery(hist_qs.values("alterado_em")[:1]),
            audit_last_by_id=Subquery(hist_qs.values("alterado_por_id")[:1]),
        )

    def _buscar_com_baixados_antigos(self, request, search_term):
        queryset_ampliado = self._get_queryset_com_auditoria(request)

        if StatusBemPatrimonialFilter.deve_ocultar_transferidos(request):
            queryset_ampliado = queryset_ampliado.exclude(status=constants.TRANSFERIDO)

        qs, use_distinct = super().get_search_results(request, queryset_ampliado, search_term)

        qs = filtrar_queryset_por_escopo(
            usuario=request.user,
            queryset=qs,
            campo_ua="unidade_administrativa",
        )

        return qs, use_distinct

    def get_queryset(self, request):
        qs = self._get_queryset_com_auditoria(
            request,
            aplicar_escopo=not self._deve_aplicar_busca_geral_todas_uos(request),
        )

        if self._deve_aplicar_filtro_padrao_baixados(request):
            qs = self._aplicar_filtro_padrao_baixados(qs)

        return qs

    def get_export_queryset(self, request):
        queryset = super().get_export_queryset(request)
        if not self._deve_aplicar_busca_geral_todas_uos(request):
            queryset = filtrar_queryset_por_escopo(
                usuario=request.user,
                queryset=queryset,
                campo_ua="unidade_administrativa",
            )

        queryset = self._anotar_baixa_data(queryset)

        if "baixados_mais_de_um_periodo" not in request.GET:
            queryset = self._aplicar_filtro_padrao_baixados(queryset)

        return queryset

    def get_import_formats(self):
        """Restringe a importação a CSV, XLS e XLSX — alinhado com a API."""
        return [CSV, XLS, XLSX]

    def get_export_formats(self):
        return [CSV, XLSX, XLS, HTML, PDFFormat]

    def get_resource_kwargs(self, request, **kwargs):
        rk = super().get_resource_kwargs(request, **kwargs)
        rk["request"] = request
        return rk

    def get_export_data(self, file_format, queryset, *args, **kwargs):
        if isinstance(file_format, PDFFormat):
            request = kwargs.get("request")
            file_format._export_request = request
            file_format._export_queryset = queryset
        return super().get_export_data(file_format, queryset, *args, **kwargs)

    def save_formset(self, request, form, formset, change):
        if formset.model is StatusBemPatrimonial:
            self.save_status(request, form, formset, change)
        formset.save()

    def save_status(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            obj.delete()
        for instance in instances:
            instance.atualizado_por = request.user
            instance.save()
        formset.save_m2m()

    def _add_view_multi_base_data(self, form):
        base = {
            "status": form.cleaned_data.get("status") or constants.AGUARDANDO_APROVACAO,
            "unidade_administrativa": form.cleaned_data.get("unidade_administrativa"),
            "nome": form.cleaned_data.get("nome"),
            "descricao": form.cleaned_data.get("descricao"),
            "valor_unitario": form.cleaned_data.get("valor_unitario"),
            "marca": form.cleaned_data.get("marca"),
            "modelo": form.cleaned_data.get("modelo"),
            "numero_processo": form.cleaned_data.get("numero_processo"),
            "foto": form.cleaned_data.get("foto"),
        }
        if base["status"] in (None, ""):
            try:
                base["status"] = BemPatrimonial._meta.get_field("status").get_default()
            except Exception:
                fld = BemPatrimonial._meta.get_field("status")
                if getattr(fld, "choices", None):
                    base["status"] = fld.choices[0][0]
        return base

    def _add_view_multi_parse_payload(self, request):
        import json

        raw = request.POST.get("multi_payload") or "[]"
        try:
            return json.loads(raw)
        except Exception:
            return []

    def _add_view_multi_to_bool(self, v):
        if isinstance(v, bool):
            return v
        if v is None:
            return False
        return str(v).strip().lower() in ("1", "true", "on", "yes", "y", "t")

    def _add_view_multi_process_row_validate_save(self, bem, idx):
        """Valida e salva o bem; retorna (bem, None) ou (None, mensagem_erro)."""
        try:
            bem.full_clean()
            bem.save()
            return bem, None
        except ValidationError as ve:
            err_msgs = (
                "; ".join(f"{k}: {', '.join(v)}" for k, v in ve.message_dict.items())
                if hasattr(ve, "message_dict")
                else str(ve)
            )
            return None, f"Linha {idx}: {err_msgs}"
        except IntegrityError as ie:
            return None, f"Linha {idx}: {str(ie)}"
        except Exception as ex:
            return None, f"Linha {idx}: Erro inesperado: {str(ex)}"

    def _add_view_multi_process_row(self, request, idx, row, base):
        localizacao = (row.get("localizacao") or "").strip() or None
        if not localizacao:
            return None, f"Linha {idx}: Informe a Localização (obrigatória)."

        numero_patrimonial_raw = (row.get("numero_patrimonial") or "").strip()
        numero_formato_antigo = self._add_view_multi_to_bool(row.get("numero_formato_antigo"))
        sem_numeracao = self._add_view_multi_to_bool(row.get("sem_numeracao"))
        numero_patrimonial = None if sem_numeracao else (numero_patrimonial_raw or None)
        bem = BemPatrimonial(
            criado_por=request.user,
            numero_patrimonial=numero_patrimonial,
            numero_formato_antigo=numero_formato_antigo,
            sem_numeracao=sem_numeracao,
            localizacao=localizacao,
            **base,
        )
        return self._add_view_multi_process_row_validate_save(bem, idx)

    def _add_view_multi_process_linhas(self, request, linhas, base):
        criados, errors = [], []
        with transaction.atomic():
            for idx, row in enumerate(linhas, start=1):
                bem, erro = self._add_view_multi_process_row(request, idx, row, base)
                if erro:
                    errors.append(erro)
                elif bem:
                    criados.append(bem)
            if errors:
                transaction.set_rollback(True)
        return criados, errors

    def _add_view_handle_multi_post(self, request, form_url, extra_context):
        post = request.POST.copy()
        post["cadastro_modo"] = "multi"
        post["sem_numeracao"] = "on"
        post["numero_patrimonial"] = ""
        post["numero_formato_antigo"] = ""
        form_cls = self.get_form(request)
        form = form_cls(post, request.FILES)
        if not form.is_valid():
            return super().add_view(request, form_url, extra_context)
        linhas = self._add_view_multi_parse_payload(request)
        if not linhas:
            form.add_error(None, "Adicione ao menos uma linha no modo Múltiplos Bens.")
            return super().add_view(request, form_url, extra_context)
        base = self._add_view_multi_base_data(form)
        criados, errors = self._add_view_multi_process_linhas(request, linhas, base)
        if errors:
            for e in errors:
                messages.error(request, e)
            form.add_error(
                None,
                "Não foi possível concluir o cadastro em lote. Corrija as linhas com erro e tente novamente.",
            )
            return super().add_view(request, form_url, extra_context)
        messages.success(request, f"{len(criados)} bens criados com sucesso.")
        changelist_url = reverse(f"admin:{self.model._meta.app_label}_{self.model._meta.model_name}_changelist")
        return HttpResponseRedirect(changelist_url)

    def add_view(self, request, form_url="", extra_context=None):
        """
        Intercepta o POST no modo 'multi': valida form base, payload das linhas e cria N bens.
        """
        if request.method == "POST" and request.POST.get("cadastro_modo") == "multi":
            return self._add_view_handle_multi_post(request, form_url, extra_context)
        return super().add_view(request, form_url, extra_context)

    def render_change_form(self, request, context, *args, **kwargs):
        """
        Renderiza o formulário e injeta o bloco do modo múltiplo em um ponto seguro,
        mesmo sem o campo 'foto' no layout.
        """
        response = super().render_change_form(request, context, *args, **kwargs)

        server_payload = request.POST.get("multi_payload") or "[]"
        is_multi_by_radio = request.POST.get("cadastro_modo") == "multi"
        has_rows_payload = bool(server_payload.strip()) and server_payload.strip() not in ("[]", "")
        force_multi = "1" if (is_multi_by_radio or has_rows_payload) else "0"

        from django.utils.safestring import mark_safe

        anchor = format_html(
            '<div id="multi-inline-root" data-force-multi="{}"></div>'
            '<script id="multi-inline-data" type="application/json">{}</script>',
            force_multi,
            mark_safe(server_payload),
        )

        try:
            html = response.rendered_content
            if HTML_END_FORM_CONTAINER in html:
                html = html.replace(
                    HTML_END_FORM_CONTAINER,
                    anchor + HTML_END_FORM_CONTAINER,
                )
            elif HTML_END_FORM in html:
                html = html.replace(HTML_END_FORM, anchor + HTML_END_FORM)
            response.content = html.encode(response.charset)
        except Exception:
            pass

        return response

    @admin.display(description="Última alteração", ordering="audit_last_at")
    def alterado_em_ultimo(self, obj):
        return getattr(obj, "audit_last_at", None)

    @admin.display(description="Alterado por")
    def alterado_por_ultimo(self, obj):
        user_id = getattr(obj, "audit_last_by_id", None)
        if not user_id:
            return "—"
        user_model = get_user_model()
        try:
            u = user_model.objects.only("first_name", "last_name", "username").get(id=user_id)
            return u.get_full_name() or u.username
        except user_model.DoesNotExist:
            return "—"

    def get_inline_instances(self, request, obj=None):
        if obj is None:
            return []
        return super().get_inline_instances(request, obj)

    @admin.display(description="Foto")
    def thumb(self, obj):
        if getattr(obj, "foto", None) and hasattr(obj.foto, "url") and obj.foto.url:
            return format_html(
                '<img src="{}" style="height:48px;width:48px;object-fit:cover;border-radius:6px;border:1px solid #e5e7eb;" />',  # noqa E501
                obj.foto.url,
            )
        return "—"

    @admin.display(description="Pré-visualização")
    def foto_preview(self, obj):
        try:
            if obj and obj.pk and getattr(obj, "foto", None) and hasattr(obj.foto, "url") and obj.foto.url:
                return format_html(
                    '<a href="{}" target="_blank" rel="noopener">'
                    '<img src="{}" style="max-height:200px;border-radius:8px;border:1px solid #e5e7eb;padding:4px;background:#fff;" />'  # noqa E501
                    "</a>",
                    obj.foto.url,
                    obj.foto.url,
                )
        except Exception:
            pass
        return "—"

    def _aplicar_filtros_autocomplete_bem(self, request, qs, use_distinct):
        app_label = request.GET.get("app_label")
        model_name = request.GET.get("model_name")
        field_name = request.GET.get("field_name")

        if not (
            app_label == "bem_patrimonial"
            and model_name in ("movimentacaobensitem", "baixafisicabensitem", "transferenciabensitem")
            and field_name == "bem"
        ):
            return qs, use_distinct

        qs = qs.filter(status=constants.APROVADO)

        if model_name == "transferenciabensitem":
            uo_referencia_id = obter_unidade_orcamentaria_id_do_usuario(request.user)
            if not uo_referencia_id:
                return qs.none(), use_distinct

            qs = qs.filter(unidade_administrativa__unidade_orcamentaria_id=uo_referencia_id)

            ua_origem = request.GET.get("ua_origem")
            uo_origem = request.GET.get("uo_origem")
            if ua_origem:
                qs = qs.filter(unidade_administrativa_id=ua_origem)
            elif uo_origem and str(uo_origem) != str(uo_referencia_id):
                return qs.none(), use_distinct

            qs = qs.annotate(
                autocomplete_label_transferencia=Concat(
                    "unidade_administrativa__codigo",
                    models.Value(" - "),
                    "unidade_administrativa__sigla",
                    models.Value(" | "),
                    "numero_patrimonial",
                    models.Value(" - "),
                    "nome",
                    output_field=models.CharField(),
                )
            )
        else:
            ua_origem = request.GET.get("ua_origem")
            if not ua_origem:
                return qs.none(), use_distinct
            qs = qs.filter(unidade_administrativa_id=ua_origem)

        exclude_bens = request.GET.get("exclude_bens")
        if not exclude_bens:
            return qs, use_distinct

        ids = [int(pk) for pk in exclude_bens.split(",") if pk.isdigit()]
        if ids:
            qs = qs.exclude(pk__in=ids)

        return qs, use_distinct

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context=extra_context)

        if getattr(request, "_busca_com_baixados_antigos", False):
            params = request.GET.copy()
            params["baixados_mais_de_um_periodo"] = "1"
            return HttpResponseRedirect(f"{request.path}?{params.urlencode()}")

        return response

    def get_search_results(self, request, queryset, search_term):
        request._busca_com_baixados_antigos = False

        qs, use_distinct = super().get_search_results(request, queryset, search_term)

        if request.path.endswith("/autocomplete/"):
            if request.GET.get("model_name") != "transferenciabensitem":
                qs = filtrar_queryset_por_escopo(
                    usuario=request.user,
                    queryset=qs,
                    campo_ua="unidade_administrativa",
                )
            return self._aplicar_filtros_autocomplete_bem(request, qs, use_distinct)

        if not self._deve_aplicar_busca_geral_todas_uos(request):
            qs = filtrar_queryset_bem_por_escopo_com_transferencia(request.user, qs)

        if search_term and "baixados_mais_de_um_periodo" not in request.GET and not qs.exists():
            request._busca_com_baixados_antigos = True
            return self._buscar_com_baixados_antigos(request, search_term)

        return qs, use_distinct
