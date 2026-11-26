__all__ = [
    "IndexView",
    "BaseModelListView",
    "BaseModelCreateView",
    "BaseModelUpdateView",
    "BaseModelDeleteView",
]

from urllib.parse import urlencode

from django.apps import apps
from django.urls import reverse, NoReverseMatch, reverse_lazy
from django.shortcuts import redirect
from django.db import models
from django.db.models import ProtectedError, RestrictedError
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import (
    TemplateView,
    ListView,
    CreateView,
    UpdateView,
    DeleteView,
)
from django.db.models import Q


class IndexView(TemplateView):
    """
    Вьюха - страничка с ссылками на все таблицы.
    """

    template_name = "main/common/index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        groups_map = {
            "Сущности": ["client", "skipass"],
            "Операции": ["passlog", "balanceoperation", "drinkpurchase"],
            "Справочники": ["location", "turnstile", "salepoint", "drink"],
        }

        available_models = {}
        for model in apps.get_app_config("main").get_models():
            model_name = model._meta.model_name
            url_name = f"main:{model_name}_list"
            try:
                available_models[model_name] = {
                    "title": model._meta.verbose_name_plural,
                    "url": reverse(url_name),
                }
            except NoReverseMatch:
                continue

        sections = []
        for group_title, model_names in groups_map.items():
            items = [
                available_models[name]
                for name in model_names
                if name in available_models
            ]
            if items:
                sections.append(
                    {
                        "group": group_title,
                        "items": items,
                    }
                )

        context["sections"] = sections
        return context


class NextUrlMixin:
    """
    Миксин - возврат пользователя туда, откуда он пришёл.
    Адрес возврата передаётся в query-параметре next (страница, сортировка,
    фильтры списка). Если next не задан или небезопасен - возврат на список.
    """

    next_param = "next"

    def get_next_url(self):
        next_url = self.request.GET.get(self.next_param) or self.request.POST.get(
            self.next_param
        )
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return next_url
        return reverse(f"main:{self.model._meta.model_name}_list")


class BaseModelListView(ListView):
    """
    Вьюха - Общий шаблон для странички list.
    Поддерживает сортировку, фильтрацию и "создать на основании".
    """

    template_name = "main/common/list.html"
    context_object_name = "rows"
    paginate_by = 25
    fields = None
    filter_fields = None

    # Параметры query, которые не относятся к фильтрам
    page_param = "page"
    sort_params = ("sort_by", "sort_order")

    def get_fields(self):
        if self.fields == "__all__":
            return [f for f in self.model._meta.fields if not f.primary_key]
        if self.fields is not None:
            return [self.model._meta.get_field(name) for name in self.fields]
        return []

    def get_sortable_fields(self):
        return self.get_fields()

    def get_filter_fields(self):
        if self.filter_fields is not None:
            return [self.model._meta.get_field(name) for name in self.filter_fields]
        return self.get_fields()

    def apply_sorting(self, queryset):
        """Применить сортировку к queryset."""
        sort_by = self.request.GET.get("sort_by")
        sort_order = self.request.GET.get("sort_order", "asc")

        if sort_by:
            sortable_field_names = [f.name for f in self.get_sortable_fields()]

            if sort_by in sortable_field_names:
                if sort_order == "desc":
                    return queryset.order_by(f"-{sort_by}")
                return queryset.order_by(sort_by)

        return queryset.order_by("-pk")

    @staticmethod
    def get_filter_type(field):
        """
        Определить вид фильтра по типу поля модели:
        select - выбор из списка (choices, ForeignKey, BooleanField);
        range - диапазон от/до (числа, даты, время);
        text - поиск по вхождению подстроки.
        """
        if field.choices or isinstance(field, (models.ForeignKey, models.BooleanField)):
            return "select"
        if isinstance(
            field,
            (
                models.IntegerField,
                models.DecimalField,
                models.FloatField,
                models.DateField,
                models.TimeField,
            ),
        ):
            return "range"
        return "text"

    @staticmethod
    def get_range_input_type(field):
        """HTML-тип input для фильтра-диапазона."""
        if isinstance(field, models.DateTimeField):
            return "datetime-local"
        if isinstance(field, models.DateField):
            return "date"
        if isinstance(field, models.TimeField):
            return "time"
        return "number"

    @staticmethod
    def get_select_options(field):
        """Варианты выбора для фильтра-списка: [(значение, подпись), ...]."""
        if isinstance(field, models.BooleanField):
            return [("true", "Да"), ("false", "Нет")]
        return [
            (str(value), label) for value, label in field.get_choices(include_blank=False)
        ]

    @staticmethod
    def parse_filter_value(field, raw_value):
        """
        Привести строку из query к python-значению поля.
        Возвращает None, если значение пустое или некорректное -
        такой фильтр просто не применяется.
        """
        if raw_value in (None, ""):
            return None
        if isinstance(field, models.BooleanField):
            return {"true": True, "false": False}.get(raw_value)

        target_field = field.target_field if field.is_relation else field
        try:
            value = target_field.to_python(raw_value)
        except ValidationError:
            return None

        if isinstance(field, models.DateTimeField) and timezone.is_naive(value):
            value = timezone.make_aware(value)
        return value

    def get_filter_lookups(self):
        """
        Собрать условия фильтрации из query в виде {lookup: значение}.
        Имена параметров: <поле> для text/select и <поле>__gte / <поле>__lte
        для диапазона.
        """
        lookups = {}
        for field in self.get_filter_fields():
            filter_type = self.get_filter_type(field)

            if filter_type == "range":
                params = {f"{field.name}__gte": f"{field.name}__gte",
                          f"{field.name}__lte": f"{field.name}__lte"}
            elif filter_type == "text":
                params = {field.name: f"{field.name}__icontains"}
            else:
                params = {field.name: field.name}

            for param, lookup in params.items():
                value = self.parse_filter_value(field, self.request.GET.get(param))
                if value is not None:
                    lookups[lookup] = value
        return lookups

    def apply_filters(self, queryset):
        """Применить фильтры к queryset."""
        return queryset.filter(**self.get_filter_lookups())

    def get_filters(self):
        """Описание фильтров для отрисовки блока фильтрации в шаблоне."""
        filters = []
        for field in self.get_filter_fields():
            filter_type = self.get_filter_type(field)
            filter_info = {
                "name": field.name,
                "display_name": field.verbose_name,
                "type": filter_type,
            }

            if filter_type == "range":
                filter_info["input_type"] = self.get_range_input_type(field)
                filter_info["value_from"] = self.request.GET.get(f"{field.name}__gte", "")
                filter_info["value_to"] = self.request.GET.get(f"{field.name}__lte", "")
            else:
                filter_info["value"] = self.request.GET.get(field.name, "")

            if filter_type == "select":
                filter_info["options"] = [
                    {
                        "value": value,
                        "label": label,
                        "selected": value == filter_info["value"],
                    }
                    for value, label in self.get_select_options(field)
                ]

            filters.append(filter_info)
        return filters

    def get_query_params(self, exclude=()):
        """Текущие query-параметры списком пар (имя, значение) без exclude."""
        return [
            (name, value)
            for name, values in self.request.GET.lists()
            if name not in exclude
            for value in values
        ]

    def get_based_on_options(self):
        """
        Варианты для "создать на основании": модели, у которых есть
        ForeignKey на текущую модель. Для каждой - url формы создания
        и имя поля, в которое подставляется выбранный объект.
        """
        options = []
        for rel in self.model._meta.related_objects:
            if not isinstance(rel.field, models.ForeignKey):
                continue
            related_model = rel.related_model
            try:
                create_url = reverse(f"main:{related_model._meta.model_name}_create")
            except NoReverseMatch:
                continue
            options.append(
                {
                    "title": related_model._meta.verbose_name,
                    "url": create_url,
                    "field_name": rel.field.name,
                }
            )
        return options

    def get_valid_page_url(self):
        """
        Если номер страницы из query более не валиден (например, после
        удаления последней записи на странице), вернуть url с ближайшей
        существующей страницей и теми же остальными query. Иначе - None.
        """
        page = self.request.GET.get(self.page_param)
        if page is None or page == "last":
            return None

        queryset = self.get_queryset()
        paginator = self.get_paginator(queryset, self.get_paginate_by(queryset))
        try:
            number = int(page)
        except ValueError:
            number = 1
        number = min(max(number, 1), paginator.num_pages)

        if str(number) == page:
            return None

        params = self.request.GET.copy()
        params[self.page_param] = number
        return f"{self.request.path}?{params.urlencode()}"

    def get(self, request, *args, **kwargs):
        valid_page_url = self.get_valid_page_url()
        if valid_page_url:
            return redirect(valid_page_url)
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = self.apply_filters(queryset)
        return self.apply_sorting(queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        model = self.model
        model_name = model._meta.model_name
        fields = self.get_fields()
        sortable_fields = self.get_sortable_fields()

        # Текущий адрес - сюда вернётся пользователь после создания/изменения/удаления
        next_query = urlencode({"next": self.request.get_full_path()})

        # Подготовка заголовков с информацией о сортировке
        headers = []
        sort_by = self.request.GET.get("sort_by")
        sort_order = self.request.GET.get("sort_order", "asc")

        for field in fields:
            is_sortable = field in sortable_fields
            header_info = {
                "display_name": field.verbose_name,
                "sortable": is_sortable,
            }

            if is_sortable:
                header_info["field_name"] = field.name
                header_info["is_sorted"] = sort_by == field.name
                header_info["sort_order"] = (
                    sort_order if header_info["is_sorted"] else None
                )
                header_info["next_sort_order"] = (
                    "desc" if header_info["sort_order"] == "asc" else "asc"
                )

            headers.append(header_info)

        context["headers"] = headers

        context["title"] = model._meta.verbose_name_plural
        context["create_url"] = f"{reverse(f'main:{model_name}_create')}?{next_query}"

        # Фильтрация
        filter_names = set()
        for field in self.get_filter_fields():
            filter_names.update(
                {field.name, f"{field.name}__gte", f"{field.name}__lte"}
            )
        context["filters"] = self.get_filters()
        context["has_active_filters"] = any(
            value for name, value in self.get_query_params() if name in filter_names
        )
        context["sort_query_params"] = [
            (name, value)
            for name, value in self.get_query_params()
            if name in self.sort_params
        ]
        context["page_query_params"] = self.get_query_params(exclude=[self.page_param])
        context["filter_reset_url"] = f"?{urlencode(context['sort_query_params'])}"

        context["based_on_options"] = self.get_based_on_options()

        rows = []
        for obj in context["object_list"]:
            values = []
            for field in fields:
                display_method = getattr(obj, f"get_{field.name}_display", None)
                val = display_method() if display_method else getattr(obj, field.name)
                values.append("—" if val is None or val == "" else val)

            rows.append(
                {
                    "pk": obj.pk,
                    "values": values,
                    "edit_url": (
                        f"{reverse(f'main:{model_name}_edit', args=[obj.pk])}?{next_query}"
                    ),
                    "delete_url": (
                        f"{reverse(f'main:{model_name}_delete', args=[obj.pk])}?{next_query}"
                    ),
                }
            )

        context["rows"] = rows
        return context


class BaseFormMixin(NextUrlMixin):
    template_name = "main/common/form.html"
    fields = "__all__"

    def get_success_url(self):
        return self.get_next_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_next_url()
        return context


class BaseModelCreateView(BaseFormMixin, CreateView):
    """
    Вьюха - Общий шаблон для странички form при создании.
    Значения полей можно подставить через query (?client=5) -
    используется кнопкой "создать на основании".
    """

    def get_initial(self):
        initial = super().get_initial()
        for field in self.model._meta.concrete_fields:
            if field.editable and not field.primary_key and field.name in self.request.GET:
                initial[field.name] = self.request.GET[field.name]
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"Добавление: {self.model._meta.verbose_name}"
        return context


class BaseModelUpdateView(BaseFormMixin, UpdateView):
    """
    Вьюха - Общий шаблон для странички form при редактировании.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"Редактирование: {self.object}"
        return context


class BaseModelDeleteView(NextUrlMixin, DeleteView):
    """
    Вьюха - Общий шаблон для удаления.
    """

    http_method_names = ["post"]

    def get_success_url(self):
        return self.get_next_url()

    def form_valid(self, form):
        try:
            result = super().form_valid(form)
            return result
        except (ProtectedError, RestrictedError) as e:
            messages.error(
                self.request,
                "Невозможно удалить запись: она используется в других местах. "
                "Пожалуйста, удалите связанные данные или отмените операцию.",
            )
            return redirect(self.get_success_url())
