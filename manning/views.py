import json

from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.http import Http404
from django.utils.html import escape

from .forms import SessionAreaForm, WorkSessionCreateForm
from django.db.models import Case, IntegerField, Sum, When

from manhour.models import Assignment as ManhourAssignment
from manhour.models import DefaultWorkerDirectory
from manhour.models import WorkSession as ManhourWorkSession
from manhour.models import Worker as ManhourWorker
from manhour.models import Workplace
from manhour.workplaces import get_workplace_label, normalize_workplace

from .models import (
    Manning,
    MemoDefault,
    SessionArea,
    WorkSession,
    WorkerDirectory,
    AreaTemplate,
    AreaTemplateItem,
    WorkPackage,
)

WORKPLACE_SESSION_KEY = "workplace"


def _get_current_workplace(request):
    current = request.session.get(WORKPLACE_SESSION_KEY)
    return normalize_workplace(current)


def _get_session_or_404(request, session_id):
    """Return a Manning session only when it belongs to the selected workplace.

    Use this helper for every endpoint that changes session data.
    """
    return get_object_or_404(
        WorkSession,
        id=session_id,
        site=_get_current_workplace(request),
    )


def _get_visible_session_or_404(session_id):
    """Return a session for read-only pages shared by all workplaces."""
    return get_object_or_404(WorkSession, id=session_id)


MEMO_LABEL_DEFAULTS = {
    "sec_important": "[업무 전달]",
    "sec_morning": "[오전 업무]",
    "morning_tool": "Tool 준비",
    "morning_material": "자재 준비",
    "morning_bench": "작업대 준비",
    "morning_towing": "Towing",
    "sec_afternoon": "[오후 업무]",
    "afternoon_cleanup": "정리 정돈",
    "afternoon_card": "Card 100%",
    "afternoon_towing": "Towing",
    "sec_special": "[특이 사항]",
}


def _memo_site_key(session):
    return _resolve_workplace_key(session.site) or session.site or ""


def _site_memo_defaults(session):
    obj = MemoDefault.objects.filter(site=_memo_site_key(session)).first()
    return obj.settings if obj and isinstance(obj.settings, dict) else {}


def _effective_memo_settings(session):
    """Session overrides on top of the workplace default layout."""
    site = _site_memo_defaults(session)
    saved = session.memo_labels if isinstance(session.memo_labels, dict) else {}
    site_labels = {
        key: (site.get(key) or default)
        for key, default in MEMO_LABEL_DEFAULTS.items()
    }
    return {
        "site_labels": site_labels,
        "labels": {
            key: (saved.get(key) or site_labels[key]) for key in MEMO_LABEL_DEFAULTS
        },
        "hidden": _clean_memo_hidden(
            saved["_hidden"] if "_hidden" in saved else site.get("_hidden")
        ),
        "custom": _clean_memo_custom(
            saved["_custom"] if "_custom" in saved else site.get("_custom")
        ),
    }


def _get_memo_labels(session):
    return _effective_memo_settings(session)["labels"]


MEMO_LABEL_CONTENT = {
    "sec_important": "important_process",
    "morning_tool": "morning_tool",
    "morning_material": "morning_material",
    "morning_bench": "morning_bench",
    "morning_towing": "morning_towing",
    "afternoon_cleanup": "afternoon_cleanup",
    "afternoon_card": "afternoon_card",
    "afternoon_towing": "afternoon_towing",
    "sec_special": "special_note",
}


def _memo_label_fields(session):
    labels = _get_memo_labels(session)
    return [
        {
            "key": key,
            "default": default,
            "value": labels[key],
            "content": MEMO_LABEL_CONTENT.get(key, ""),
        }
        for key, default in MEMO_LABEL_DEFAULTS.items()
    ]


MEMO_SECTION_CHILDREN = {
    "sec_important": [],
    "sec_morning": [
        "morning_tool",
        "morning_material",
        "morning_bench",
        "morning_towing",
    ],
    "sec_afternoon": ["afternoon_cleanup", "afternoon_card", "afternoon_towing"],
    "sec_special": [],
}


def _saved_memo_settings(memo_labels):
    return memo_labels if isinstance(memo_labels, dict) else {}


def _clean_memo_hidden(raw):
    if not isinstance(raw, list):
        return []
    return [key for key in raw if key in MEMO_LABEL_DEFAULTS]


def _clean_memo_custom(raw):
    result = {}
    if not isinstance(raw, dict):
        return result
    for section in MEMO_SECTION_CHILDREN:
        rows = raw.get(section)
        if not isinstance(rows, list):
            continue
        cleaned = [
            {"label": str(row.get("label", "")), "text": str(row.get("text", ""))}
            for row in rows
            if isinstance(row, dict)
        ]
        if cleaned:
            result[section] = cleaned
    return result


def _expand_memo_hidden(hidden):
    expanded = set(hidden)
    for section, children in MEMO_SECTION_CHILDREN.items():
        if section in expanded:
            expanded.update(children)
    return expanded


def _memo_settings_sections(session):
    effective = _effective_memo_settings(session)
    labels = effective["labels"]
    hidden = set(effective["hidden"])

    def field(key):
        return {
            "key": key,
            "label": labels[key],
            "default": effective["site_labels"][key],
            "content": MEMO_LABEL_CONTENT.get(key, ""),
            "deleted": key in hidden,
        }

    return [
        {
            **field(section),
            "items": [field(key) for key in children],
            "custom": effective["custom"].get(section, []),
        }
        for section, children in MEMO_SECTION_CHILDREN.items()
    ]


def _memo_display_state(session):
    effective = _effective_memo_settings(session)
    return {
        "memo_hidden": sorted(_expand_memo_hidden(effective["hidden"])),
        "memo_custom": effective["custom"],
    }


def _is_memo_admin(request):
    user = getattr(request, "user", None)
    return request.session.get("user_role") == "admin" or bool(
        user and user.is_superuser
    )


def _parse_memo_settings_post(post, keep_text=True):
    settings = {}
    for key in MEMO_LABEL_DEFAULTS:
        posted = (post.get(f"memo_label_{key}") or "").strip()[:40]
        if posted:
            settings[key] = posted
    hidden = _clean_memo_hidden(post.getlist("memo_hidden"))
    custom = {}
    sections = post.getlist("memo_custom_section")
    labels = post.getlist("memo_custom_label")
    texts = post.getlist("memo_custom_text")
    for idx, section in enumerate(sections):
        if section not in MEMO_SECTION_CHILDREN:
            continue
        label = (labels[idx] if idx < len(labels) else "").strip()[:40]
        text = ""
        if keep_text:
            text = (texts[idx] if idx < len(texts) else "")
            text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not label and not text:
            continue
        custom.setdefault(section, []).append({"label": label, "text": text})
    settings["_hidden"] = hidden
    settings["_custom"] = custom
    return settings


def _get_editable_session_or_redirect(request, session_id):
    session = _get_visible_session_or_404(session_id)
    current_workplace = _get_current_workplace(request)
    session_workplace = _resolve_workplace_key(session.site) or session.site

    if session_workplace and current_workplace != session_workplace:
        messages.error(
            request,
            "현재 선택한 근무지에서는 이 세션을 편집할 수 없습니다.",
        )
        return None, redirect("manning:manning_dashboard", session_id=session.id)

    return session, None


def _get_area_or_404(request, area_id, **kwargs):
    """Return an area scoped through its session's workplace."""
    return get_object_or_404(
        SessionArea,
        id=area_id,
        session__site=_get_current_workplace(request),
        **kwargs,
    )


def _get_manning_or_404(request, manning_id):
    """Return a manning row scoped through its area's session workplace."""
    return get_object_or_404(
        Manning,
        id=manning_id,
        area__session__site=_get_current_workplace(request),
    )


def ensure_default_areas(session):
    if session.areas.exists():
        return False
    template_key = getattr(session, "template_type", "") or "standard"
    SessionArea.objects.bulk_create(
        [
            SessionArea(session=session, name=name, position=position)
            for position, name in _get_area_template_items(template_key)
        ]
    )
    return True


def _find_matching_manhour_session(manning_session, workplace=""):
    qs = ManhourWorkSession.objects.all()
    if workplace:
        qs = qs.filter(site=workplace)

    aircraft_reg = (manning_session.aircraft_reg or "").strip()
    if aircraft_reg:
        gibun_match = (
            qs.filter(gibunpriority__gibun=aircraft_reg, is_active=True)
            .order_by("-created_at")
            .first()
        )
        if gibun_match:
            return gibun_match

    if aircraft_reg:
        qs = qs.filter(name__icontains=aircraft_reg)
    if manning_session.work_package_name:
        qs = qs.filter(name__icontains=manning_session.work_package_name)
    return qs.order_by("-created_at").first()


def _get_default_worker_directory(workplace):
    if not workplace:
        return []
    resolved = _resolve_workplace_key(workplace)
    candidates = {workplace}
    if resolved:
        candidates.add(resolved)
    return list(
        DefaultWorkerDirectory.objects.filter(site__in=candidates)
        .values_list("name", flat=True)
        .order_by("name", "id")
    )


def _get_worker_directory(session):
    if not session:
        return []

    return list(
        WorkerDirectory.objects.filter(session=session)
        .values_list("name", flat=True)
        .order_by("name", "id")
    )


def _resolve_workplace_key(workplace):
    normalized = normalize_workplace(workplace)
    if normalized:
        return normalized
    if not workplace:
        return ""
    return (
        Workplace.objects.filter(label=workplace).values_list("code", flat=True).first()
        or ""
    )


def _get_area_templates():
    templates = list(
        AreaTemplate.objects.filter(is_active=True)
        .prefetch_related("items", "work_packages")
        .order_by("sort_order", "id")
    )
    if templates:
        return templates
    return []


def _get_area_template_choices():
    db_templates = _get_area_templates()
    if db_templates:
        return [
            {
                "id": template.id,
                "key": template.key,
                "label": template.label,
                "work_package_names": [
                    package.name
                    for package in template.work_packages.all()
                    if package.is_active
                ],
            }
            for template in db_templates
        ]
    return []


def _work_package_allows_template(work_package_name, template_key):
    if not work_package_name or not template_key:
        return False
    return WorkPackage.objects.filter(
        is_active=True,
        name__iexact=work_package_name,
        area_templates__is_active=True,
        area_templates__key__iexact=template_key,
    ).exists()


def _get_area_template_items(template_key):
    if not template_key:
        return []

    db_templates = _get_area_templates()
    if db_templates:
        for template in db_templates:
            if template.key.lower() == template_key.lower():
                return [(item.position, item.name) for item in template.items.all()]
        return []
    return []


def _normalize_template_items(items):
    normalized = []
    for position, name in items:
        normalized.append(
            (
                (position or "").strip().upper(),
                (name or "").strip().lower(),
            )
        )
    return sorted(normalized)


def _resolve_session_template_key(session):
    if not session:
        return ""
    session_items = _normalize_template_items(
        [(area.position, area.name) for area in session.areas.all()]
    )
    if not session_items:
        return ""
    for template in _get_area_templates():
        template_items = _normalize_template_items(
            [(item.position, item.name) for item in template.items.all()]
        )
        if template_items and template_items == session_items:
            return template.key
    return ""


class ManningSessionRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if not request.session.get("is_authenticated"):
            raise Http404
        workplace = _get_current_workplace(request)
        if not workplace:
            messages.error(request, "근무지를 선택해주세요.")
            return redirect("manhour:login")
        return super().dispatch(request, *args, **kwargs)


class ManningListView(ManningSessionRequiredMixin, View):
    def get(self, request):
        workplace = _get_current_workplace(request)
        active_sessions = list(
            WorkSession.objects.filter(is_active=True).order_by(
                "shift_type",
                "-created_at",
            )
        )
        for session in active_sessions:
            session.site_label = get_workplace_label(session.site)
        used_shifts = sorted({session.shift_type for session in active_sessions})
        return render(
            request,
            "manning/manning_list.html",
            {
                "active_sessions": active_sessions,
                "manhour_data_available": True,
                "used_shifts": used_shifts,
                "workplace": workplace,
            },
        )


class CreateSessionView(ManningSessionRequiredMixin, View):
    http_method_names = ["get", "post"]

    def get(self, request):
        form = WorkSessionCreateForm()
        templates = _get_area_template_choices()
        if not templates:
            messages.error(request, "템플릿이 없습니다. 먼저 템플릿을 등록해주세요.")
        return render(
            request,
            "manning/manning_create_session.html",
            {
                "form": form,
                "templates": templates,
                "selected_template": "",
            },
        )

    def post(self, request, *args, **kwargs):
        workplace = _get_current_workplace(request)
        if not workplace:
            messages.error(request, "근무지를 선택해주세요.")
            return redirect("manhour:login")

        form = WorkSessionCreateForm(request.POST)

        if form.is_valid():
            area_template = (request.POST.get("area_template") or "").strip()
            aircraft_reg = (form.cleaned_data.get("aircraft_reg") or "").strip()
            block_check = (form.cleaned_data.get("block_check") or "").strip()
            shift_type = (form.cleaned_data.get("shift_type") or "").strip()

            if (
                aircraft_reg
                and block_check
                and shift_type
                and WorkSession.objects.filter(
                    is_active=True,
                    site=workplace,
                    aircraft_reg=aircraft_reg,
                    block_check=block_check,
                    shift_type=shift_type,
                ).exists()
            ):
                messages.error(
                    request,
                    "같은 기번/A-Check/Shift로 이미 활성 세션이 있습니다.",
                )
                return render(
                    request,
                    "manning/manning_create_session.html",
                    {
                        "form": form,
                        "templates": _get_area_template_choices(),
                        "selected_template": area_template,
                    },
                )

            if not area_template:
                messages.error(request, "구역 템플릿 선택은 필수입니다.")
                return render(
                    request,
                    "manning/manning_create_session.html",
                    {
                        "form": form,
                        "templates": _get_area_template_choices(),
                        "selected_template": "",
                    },
                )

            if not _work_package_allows_template(
                form.cleaned_data.get("work_package_name"),
                area_template,
            ):
                messages.error(
                    request,
                    "선택한 Work Package에서 사용할 수 없는 템플릿입니다.",
                )
                return render(
                    request,
                    "manning/manning_create_session.html",
                    {
                        "form": form,
                        "templates": _get_area_template_choices(),
                        "selected_template": "",
                    },
                )

            selected_areas = _get_area_template_items(area_template)
            if not selected_areas:
                messages.error(request, "선택한 템플릿에 구역이 없습니다.")
                return render(
                    request,
                    "manning/manning_create_session.html",
                    {
                        "form": form,
                        "templates": _get_area_template_choices(),
                        "selected_template": area_template,
                    },
                )

            try:
                with transaction.atomic():
                    session = form.save(commit=False)
                    session.site = workplace

                    if not session.name:
                        session.name = (
                            session.work_package_name or "Maintenance Session"
                        )

                    session.is_active = True
                    session.save()

                    manhour_session = _find_matching_manhour_session(
                        session,
                        workplace=workplace,
                    )
                    if manhour_session:
                        session.manhour_session = manhour_session
                        session.save(update_fields=["manhour_session"])

                    SessionArea.objects.bulk_create(
                        [
                            SessionArea(session=session, name=name, position=position)
                            for position, name in selected_areas
                        ]
                    )

                return redirect("manning:manning_dashboard", session_id=session.id)

            except Exception as e:
                messages.error(request, f"오류가 발생했습니다: {str(e)}")
                return redirect("manning:manning_list")

        messages.error(
            request,
            "입력값을 확인해 주세요. 빨간색으로 표시된 필수 항목을 확인하세요.",
        )
        return render(
            request,
            "manning/manning_create_session.html",
            {
                "form": form,
                "templates": _get_area_template_choices(),
                "selected_template": (request.POST.get("area_template") or "").strip(),
            },
        )


class UpdateSessionView(ManningSessionRequiredMixin, View):
    http_method_names = ["get", "post"]

    def get(self, request, session_id):
        session = _get_session_or_404(request, session_id)
        form = WorkSessionCreateForm(instance=session)
        selected_template = _resolve_session_template_key(session)
        return render(
            request,
            "manning/manning_edit_session.html",
            {
                "form": form,
                "session": session,
                "templates": _get_area_template_choices(),
                "selected_template": selected_template,
            },
        )

    def post(self, request, session_id):
        workplace = _get_current_workplace(request)
        session = _get_session_or_404(request, session_id)

        form = WorkSessionCreateForm(request.POST, instance=session)
        if not form.is_valid():
            messages.error(request, "입력값을 확인해주세요.")
            return render(
                request,
                "manning/manning_edit_session.html",
                {
                    "form": form,
                    "session": session,
                    "templates": _get_area_template_choices(),
                    "selected_template": (
                        request.POST.get("area_template") or ""
                    ).strip(),
                },
            )

        area_template = (request.POST.get("area_template") or "").strip()
        template_items = (
            _get_area_template_items(area_template) if area_template else []
        )
        if area_template and not template_items:
            messages.error(request, "선택한 템플릿을 찾을 수 없습니다.")
            return render(
                request,
                "manning/manning_edit_session.html",
                {
                    "form": form,
                    "session": session,
                    "templates": _get_area_template_choices(),
                    "selected_template": area_template,
                },
            )

        if area_template and not _work_package_allows_template(
            form.cleaned_data.get("work_package_name"),
            area_template,
        ):
            messages.error(
                request,
                "선택한 Work Package에서 사용할 수 없는 템플릿입니다.",
            )
            return render(
                request,
                "manning/manning_edit_session.html",
                {
                    "form": form,
                    "session": session,
                    "templates": _get_area_template_choices(),
                    "selected_template": "",
                },
            )

        updated = form.save(commit=False)
        if not updated.name:
            updated.name = updated.work_package_name or "Maintenance Session"
        updated.save()
        if template_items:
            with transaction.atomic():
                SessionArea.objects.filter(session=session).delete()
                SessionArea.objects.bulk_create(
                    [
                        SessionArea(session=session, name=name, position=position)
                        for position, name in template_items
                    ]
                )
        matched = _find_matching_manhour_session(updated, workplace=workplace)
        if matched:
            updated.manhour_session = matched
            updated.save(update_fields=["manhour_session"])
        elif updated.manhour_session_id:
            updated.manhour_session = None
            updated.save(update_fields=["manhour_session"])
        return redirect("manning:manning_list")


class TemplateEditorView(ManningSessionRequiredMixin, View):
    def get(self, request):
        templates = AreaTemplate.objects.prefetch_related("items").order_by(
            "sort_order",
            "id",
        )
        for template in templates:
            left_items = []
            none_items = []
            right_items = []
            for item in template.items.all():
                if item.position == SessionArea.POSITION_LEFT:
                    left_items.append(item.name)
                elif item.position == SessionArea.POSITION_RIGHT:
                    right_items.append(item.name)
                else:
                    none_items.append(item.name)

            template.left_items_text = "\n".join(left_items)
            template.none_items_text = "\n".join(none_items)
            template.right_items_text = "\n".join(right_items)
        return render(
            request,
            "manning/template_editor.html",
            {
                "templates": templates,
                "positions": SessionArea.POSITION_CHOICES,
            },
        )

    def post(self, request):
        template_ids = request.POST.getlist("template_ids")
        delete_ids = set(request.POST.getlist("template_delete_ids"))

        def existing_value(prefix, raw_id, default=""):
            return request.POST.get(f"{prefix}_{raw_id}", default)

        def list_or_single_value(name):
            values = [
                value for value in request.POST.getlist(name) if value is not None
            ]
            if values:
                return values
            single_value = request.POST.get(name)
            if single_value is None:
                return []
            return [single_value]

        new_keys = list_or_single_value("new_template_key")
        new_labels = list_or_single_value("new_template_label")
        new_orders = list_or_single_value("new_template_order")
        new_left_items = list_or_single_value("new_template_left_items")
        new_none_items = list_or_single_value("new_template_none_items")
        new_right_items = list_or_single_value("new_template_right_items")

        normalized_existing_keys = []
        for raw_id in template_ids:
            if raw_id in delete_ids:
                continue
            key = (existing_value("template_key", raw_id) or "").strip()
            if key:
                normalized_existing_keys.append(key.lower())

        normalized_new_keys = [
            (key or "").strip().lower() for key in new_keys if (key or "").strip()
        ]

        all_keys = normalized_existing_keys + normalized_new_keys
        if len(all_keys) != len(set(all_keys)):
            messages.error(request, "템플릿 key가 중복되었습니다. 중복을 제거해주세요.")
            return redirect("manning:template_editor")

        def _parse_column_items(position, raw_text, start_order=0):
            lines = [line.strip() for line in (raw_text or "").splitlines()]
            parsed = []
            order = start_order
            for line in lines:
                if not line:
                    continue
                parsed.append((position, line, order))
                order += 1
            return parsed, order

        def parse_items(raw_text=None, left_text=None, none_text=None, right_text=None):
            parsed = []
            order = 0

            if left_text is not None or none_text is not None or right_text is not None:
                chunk, order = _parse_column_items("LEFT", left_text, order)
                parsed.extend(chunk)
                chunk, order = _parse_column_items("NONE", none_text, order)
                parsed.extend(chunk)
                chunk, order = _parse_column_items("RIGHT", right_text, order)
                parsed.extend(chunk)
                return parsed

            # fallback: legacy "POSITION,이름" format
            lines = [line.strip() for line in (raw_text or "").splitlines()]
            for idx, line in enumerate(lines):
                if not line:
                    continue
                parts = [part.strip() for part in line.replace("|", ",").split(",")]
                if len(parts) < 2:
                    continue
                position = parts[0].upper()
                name = ",".join(parts[1:]).strip()
                if position not in dict(SessionArea.POSITION_CHOICES):
                    continue
                if not name:
                    continue
                parsed.append((position, name, idx))
            return parsed

        try:
            with transaction.atomic():
                for idx, raw_id in enumerate(template_ids):
                    if raw_id in delete_ids:
                        AreaTemplate.objects.filter(id=raw_id).delete()
                        continue

                    key = (existing_value("template_key", raw_id) or "").strip()
                    label = (
                        existing_value("template_label", raw_id) or ""
                    ).strip() or key
                    try:
                        order = int(existing_value("template_order", raw_id, 0))
                    except (TypeError, ValueError):
                        order = 0
                    if not key:
                        continue

                    template = AreaTemplate.objects.filter(id=raw_id).first()
                    if not template:
                        continue

                    template.key = key
                    template.label = label
                    template.sort_order = order
                    template.is_active = True
                    template.save()

                    AreaTemplateItem.objects.filter(template=template).delete()
                    for position, name, order_idx in parse_items(
                        left_text=existing_value("template_left_items", raw_id, None),
                        none_text=existing_value("template_none_items", raw_id, None),
                        right_text=existing_value("template_right_items", raw_id, None),
                    ):
                        AreaTemplateItem.objects.create(
                            template=template,
                            position=position,
                            name=name,
                            sort_order=order_idx,
                        )

                for idx, raw_key in enumerate(new_keys):
                    key = (raw_key or "").strip()
                    if not key:
                        continue
                    label = (new_labels[idx] or "").strip() or key
                    try:
                        order = int(new_orders[idx])
                    except (TypeError, ValueError, IndexError):
                        order = 0

                    template, _ = AreaTemplate.objects.update_or_create(
                        key=key,
                        defaults={
                            "label": label,
                            "sort_order": order,
                            "is_active": True,
                        },
                    )
                    AreaTemplateItem.objects.filter(template=template).delete()
                    for position, name, order_idx in parse_items(
                        left_text=(
                            new_left_items[idx] if idx < len(new_left_items) else None
                        ),
                        none_text=(
                            new_none_items[idx] if idx < len(new_none_items) else None
                        ),
                        right_text=(
                            new_right_items[idx] if idx < len(new_right_items) else None
                        ),
                    ):
                        AreaTemplateItem.objects.create(
                            template=template,
                            position=position,
                            name=name,
                            sort_order=order_idx,
                        )

            return redirect("manning:template_editor")
        except Exception as exc:
            messages.error(request, f"템플릿 저장 중 오류가 발생했습니다: {exc}")
            return redirect("manning:template_editor")


class DeleteSessionView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, session_id):
        session = _get_session_or_404(request, session_id)
        session.delete()
        return redirect("manning:manning_list")


class ManningDashboardView(ManningSessionRequiredMixin, View):
    def get(self, request, session_id):
        workplace = _get_current_workplace(request)
        session = _get_visible_session_or_404(session_id)
        is_same_site = (session.site or workplace) == workplace
        if is_same_site:
            ensure_default_areas(session)
        show_empty_assignments = request.GET.get("no_assignments") == "1"
        session_areas = (
            session.areas.all()
            .prefetch_related("manning_set")
            .annotate(
                position_order=Case(
                    When(position=SessionArea.POSITION_LEFT, then=0),
                    When(position=SessionArea.POSITION_RIGHT, then=1),
                    default=2,
                    output_field=IntegerField(),
                )
            )
            .order_by("position_order", "ordering", "id")
        )
        left_names = set()
        none_names = set()
        right_names = set()
        target_workplace = session.site or workplace
        manhour_session = session.manhour_session or _find_matching_manhour_session(
            session,
            workplace=target_workplace,
        )
        manhour_hours = {}
        has_assignments = False
        if manhour_session:
            has_assignments = ManhourAssignment.objects.filter(
                work_item__session=manhour_session
            ).exists()
            manhour_hours = {
                row["worker__name"]: float(row["total"] or 0)
                for row in ManhourAssignment.objects.filter(
                    work_item__session=manhour_session
                )
                .values("worker__name")
                .annotate(total=Sum("allocated_mh"))
            }

        for area in session_areas:
            for manning in area.manning_set.all():
                manning.display_hours = manhour_hours.get(manning.worker_name)
                if area.position == SessionArea.POSITION_LEFT:
                    left_names.add(manning.worker_name)
                elif area.position == SessionArea.POSITION_RIGHT:
                    right_names.add(manning.worker_name)
                else:
                    none_names.add(manning.worker_name)
        worker_names = (
            ManhourWorker.objects.filter(session__site=target_workplace)
            .values_list("name", flat=True)
            .distinct()
            .order_by("name")
        )
        all_workers = [{"name": name} for name in worker_names]
        return render(
            request,
            "manning/manning_dashboard.html",
            {
                "session": session,
                "memo_custom": _effective_memo_settings(session)["custom"],
                "memo_labels": {
                    key: (
                        value[1:-1].strip()
                        if value.startswith("[") and value.endswith("]")
                        else value
                    )
                    for key, value in _get_memo_labels(session).items()
                },
                "session_areas": session_areas,
                "all_workers": all_workers,
                "is_same_site": is_same_site,
                "show_empty_assignments": show_empty_assignments,
                "has_assignments": has_assignments,
                "left_unique_count": len(left_names),
                "none_unique_count": len(none_names),
                "right_unique_count": len(right_names),
            },
        )


class AssignmentRedirectView(ManningSessionRequiredMixin, View):
    def get(self, request, session_id):
        workplace = _get_current_workplace(request)
        manning_session = _get_session_or_404(request, session_id)
        target_workplace = manning_session.site or workplace
        target = manning_session.manhour_session
        if not target:
            target = _find_matching_manhour_session(
                manning_session,
                workplace=target_workplace,
            )
            if target:
                manning_session.manhour_session = target
                manning_session.save(update_fields=["manhour_session"])
        if not target:
            messages.error(
                request,
                "manhour 세션을 찾지 못했습니다. 이름에 기번/작업패키지를 포함하세요.",
            )
            return redirect("manning:manning_dashboard", session_id=session_id)
        if not ManhourAssignment.objects.filter(work_item__session=target).exists():
            messages.warning(request, "작업 배정/시간 입력 데이터가 없습니다.")
            target_url = reverse("manning:manning_dashboard", args=[session_id])
            return redirect(f"{target_url}?no_assignments=1")
        return redirect("manhour:result_view", session_id=target.id)


class PopulateAreasView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, session_id):
        session = _get_session_or_404(request, session_id)
        ensure_default_areas(session)
        return redirect("manning:manning_dashboard", session_id=session.id)


class AddAreaView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, session_id):
        session = _get_session_or_404(request, session_id)
        form = SessionAreaForm(request.POST)
        if form.is_valid():
            area = form.save(commit=False)
            area.session = session
            area.save()
        else:
            messages.error(request, "구역 추가에 실패했습니다. 입력값을 확인해주세요.")
        return redirect("manning:manning_dashboard", session_id=session.id)


class UpdateAreaView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, area_id):
        area = _get_area_or_404(request, area_id)
        form = SessionAreaForm(request.POST, instance=area)
        if form.is_valid():
            form.save()
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"status": "success"})
        else:
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse(
                    {"status": "error", "errors": form.errors}, status=400
                )
            messages.error(request, "구역 정보 수정에 실패했습니다.")
        return redirect("manning:manning_dashboard", session_id=area.session_id)


class DeleteAreaView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, area_id):
        area = _get_area_or_404(request, area_id)
        session_id = area.session_id
        area.delete()
        return redirect("manning:manning_dashboard", session_id=session_id)


class BatchManningView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body.decode("utf-8"))
        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "Invalid payload"}, status=400
            )

        area_id = payload.get("area_id")
        worker_names = payload.get("worker_names") or []
        if not area_id or not isinstance(worker_names, list):
            return JsonResponse(
                {"status": "error", "message": "Invalid data"}, status=400
            )

        area = _get_area_or_404(request, area_id)
        cleaned = [name.strip() for name in worker_names if name and name.strip()]

        if not cleaned:
            return JsonResponse(
                {"status": "error", "message": "No workers"}, status=400
            )

        existing = {manning.worker_name: manning for manning in area.manning_set.all()}
        for name in cleaned:
            if name in existing:
                continue
            Manning.objects.create(area=area, worker_name=name, hours=0)

        return JsonResponse({"status": "success"})


class UpdateManningHoursView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, manning_id):
        manning = _get_manning_or_404(request, manning_id)
        raw_hours = (request.POST.get("hours") or "").strip()
        try:
            hours_value = float(raw_hours)
        except (TypeError, ValueError):
            return JsonResponse(
                {"status": "error", "message": "Invalid hours"}, status=400
            )
        manning.hours = hours_value
        manning.save(update_fields=["hours"])
        return JsonResponse({"status": "success"})


class MemoDefaultSaveView(ManningSessionRequiredMixin, View):
    def post(self, request, session_id):
        if not _is_memo_admin(request):
            return JsonResponse({"status": "forbidden"}, status=403)
        session, redirect_response = _get_editable_session_or_redirect(
            request, session_id
        )
        if redirect_response:
            return JsonResponse({"status": "error"}, status=404)
        settings = _parse_memo_settings_post(request.POST, keep_text=False)
        MemoDefault.objects.update_or_create(
            site=_memo_site_key(session), defaults={"settings": settings}
        )
        return JsonResponse({"status": "success"})


class AreaBulkEditView(ManningSessionRequiredMixin, View):
    def get(self, request, session_id):
        session, redirect_response = _get_editable_session_or_redirect(
            request,
            session_id,
        )
        if redirect_response:
            return redirect_response
        resolved_site = _resolve_workplace_key(session.site)
        workplace = resolved_site or _get_current_workplace(request)
        session_areas = (
            session.areas.all()
            .prefetch_related("manning_set")
            .annotate(
                position_order=Case(
                    When(position=SessionArea.POSITION_LEFT, then=0),
                    When(position=SessionArea.POSITION_RIGHT, then=1),
                    When(position=SessionArea.POSITION_NONE, then=2),
                    default=3,
                    output_field=IntegerField(),
                )
            )
            .order_by("position_order", "ordering", "id")
        )
        worker_names = _get_worker_directory(session)
        default_worker_names = _get_default_worker_directory(workplace)

        def memo_to_text(value):
            return (
                (value or "")
                .replace("<br />", "\n")
                .replace("<br/>", "\n")
                .replace("<br>", "\n")
            )

        memo_values = {
            "important_process": memo_to_text(session.important_process),
            "morning_tool": memo_to_text(session.morning_tool),
            "morning_material": memo_to_text(session.morning_material),
            "morning_bench": memo_to_text(session.morning_bench),
            "morning_towing": memo_to_text(session.morning_towing),
            "afternoon_cleanup": memo_to_text(session.afternoon_cleanup),
            "afternoon_card": memo_to_text(session.afternoon_card),
            "afternoon_towing": memo_to_text(session.afternoon_towing),
            "special_note": memo_to_text(session.special_note),
        }
        memo_just_saved = request.session.get("manning_memo_saved") == session.pk
        if memo_just_saved:
            request.session.pop("manning_memo_saved")

        return render(
            request,
            "manning/manning_dashboard_edit.html",
            {
                "session": session,
                "session_areas": session_areas,
                "worker_names": list(worker_names),
                "default_worker_names": list(default_worker_names),
                "memo_values": memo_values,
                "memo_just_saved": memo_just_saved,
                "memo_labels": _get_memo_labels(session),
                "memo_sections": _memo_settings_sections(session),
                **_memo_display_state(session),
                "is_memo_admin": _is_memo_admin(request),
                "errors": [],
            },
        )

    def post(self, request, session_id):
        session, redirect_response = _get_editable_session_or_redirect(
            request,
            session_id,
        )
        if redirect_response:
            return redirect_response
        errors = []
        area_ids = request.POST.getlist("area_id")
        area_names = request.POST.getlist("area_name")
        area_positions = request.POST.getlist("area_position")
        area_workers = request.POST.getlist("area_workers")
        area_orders = request.POST.getlist("area_order")
        delete_ids = set(request.POST.getlist("area_delete"))

        new_names = request.POST.getlist("new_area_name")
        new_positions = request.POST.getlist("new_area_position")
        new_workers = request.POST.getlist("new_area_workers")
        new_orders = request.POST.getlist("new_area_order")
        session_memo = (request.POST.get("session_memo") or "").strip()

        def normalize_text(value):
            text = escape((value or "").strip())
            return text.replace("\r\n", "\n").replace("\r", "\n")

        def to_html(text):
            return (text or "").replace("\n", "<br>")

        important_process = normalize_text(request.POST.get("important_process"))
        morning_tool = normalize_text(request.POST.get("morning_tool"))
        morning_material = normalize_text(request.POST.get("morning_material"))
        morning_bench = normalize_text(request.POST.get("morning_bench"))
        morning_towing = normalize_text(request.POST.get("morning_towing"))
        afternoon_cleanup = normalize_text(request.POST.get("afternoon_cleanup"))
        afternoon_card = normalize_text(request.POST.get("afternoon_card"))
        afternoon_towing = normalize_text(request.POST.get("afternoon_towing"))
        special_note = normalize_text(request.POST.get("special_note"))

        settings_posted = any(
            f"memo_label_{key}" in request.POST for key in MEMO_LABEL_DEFAULTS
        )
        if settings_posted:
            memo_labels = _parse_memo_settings_post(request.POST)
            expanded_hidden = _expand_memo_hidden(memo_labels["_hidden"])
            custom_rows = memo_labels["_custom"]
        else:
            effective = _effective_memo_settings(session)
            memo_labels = dict(effective["labels"])
            expanded_hidden = _expand_memo_hidden(effective["hidden"])
            custom_rows = effective["custom"]

        if "sec_important" in expanded_hidden:
            important_process = ""
        if "sec_special" in expanded_hidden:
            special_note = ""
        if "morning_tool" in expanded_hidden:
            morning_tool = ""
        if "morning_material" in expanded_hidden:
            morning_material = ""
        if "morning_bench" in expanded_hidden:
            morning_bench = ""
        if "morning_towing" in expanded_hidden:
            morning_towing = ""
        if "afternoon_cleanup" in expanded_hidden:
            afternoon_cleanup = ""
        if "afternoon_card" in expanded_hidden:
            afternoon_card = ""
        if "afternoon_towing" in expanded_hidden:
            afternoon_towing = ""

        labels = {
            **MEMO_LABEL_DEFAULTS,
            **{k: v for k, v in memo_labels.items() if k in MEMO_LABEL_DEFAULTS},
        }
        esc_label = lambda key: escape(labels[key])

        def custom_lines(section):
            if section in expanded_hidden:
                return []
            lines = []
            for row in custom_rows.get(section, []):
                body = to_html(escape(row["text"]))
                if row["label"] and body:
                    lines.append(
                        f'{escape(row["label"])}: <span class="text-primary">{body}</span>'
                    )
                elif row["label"]:
                    lines.append(escape(row["label"]))
                else:
                    lines.append(f'<span class="text-primary">{body}</span>')
            return lines

        memo_sections = []
        important_items = (
            [f'<span class="text-primary">{to_html(important_process)}</span>']
            if important_process
            else []
        ) + custom_lines("sec_important")
        if important_items:
            memo_sections.append(
                f"<div><strong>{esc_label('sec_important')}</strong><br>"
                f"{'<br>'.join(important_items)}</div>"
            )

        morning_items = []
        if morning_tool:
            morning_items.append(
                f'{esc_label("morning_tool")}: <span class="text-primary">{to_html(morning_tool)}</span>'
            )
        if morning_material:
            morning_items.append(
                f'{esc_label("morning_material")}: <span class="text-primary">{to_html(morning_material)}</span>'
            )
        if morning_bench:
            morning_items.append(
                f'{esc_label("morning_bench")}: <span class="text-primary">{to_html(morning_bench)}</span>'
            )
        if morning_towing:
            morning_items.append(
                f'{esc_label("morning_towing")}: <span class="text-primary">{to_html(morning_towing)}</span>'
            )
        morning_items.extend(custom_lines("sec_morning"))
        if morning_items:
            memo_sections.append(
                f"<div><strong>{esc_label('sec_morning')}</strong><br>"
                f"{'<br>'.join(morning_items)}</div>"
            )

        afternoon_items = []
        if afternoon_cleanup:
            afternoon_items.append(
                f'{esc_label("afternoon_cleanup")}: <span class="text-primary">{to_html(afternoon_cleanup)}</span>'
            )
        if afternoon_card:
            afternoon_items.append(
                f'{esc_label("afternoon_card")}: <span class="text-primary">{to_html(afternoon_card)}</span>'
            )
        if afternoon_towing:
            afternoon_items.append(
                f'{esc_label("afternoon_towing")}: <span class="text-primary">{to_html(afternoon_towing)}</span>'
            )
        afternoon_items.extend(custom_lines("sec_afternoon"))
        if afternoon_items:
            memo_sections.append(
                f"<div><strong>{esc_label('sec_afternoon')}</strong><br>"
                f"{'<br>'.join(afternoon_items)}</div>"
            )

        special_items = (
            [f'<span class="text-primary">{to_html(special_note)}</span>']
            if special_note
            else []
        ) + custom_lines("sec_special")
        if special_items:
            memo_sections.append(
                f'<div><span class="fw-bold text-danger">{esc_label("sec_special")}</span><br>'
                f"{'<br>'.join(special_items)}</div>"
            )

        if memo_sections:
            session_memo = "<br>".join(memo_sections)
        elif settings_posted:
            session_memo = ""

        with transaction.atomic():
            session.memo = session_memo
            session.memo_labels = memo_labels
            session.important_process = important_process
            session.morning_tool = morning_tool
            session.morning_material = morning_material
            session.morning_bench = morning_bench
            session.morning_towing = morning_towing
            session.afternoon_cleanup = afternoon_cleanup
            session.afternoon_card = afternoon_card
            session.afternoon_towing = afternoon_towing
            session.special_note = special_note
            session.save(
                update_fields=[
                    "memo",
                    "memo_labels",
                    "important_process",
                    "morning_tool",
                    "morning_material",
                    "morning_bench",
                    "morning_towing",
                    "afternoon_cleanup",
                    "afternoon_card",
                    "afternoon_towing",
                    "special_note",
                ]
            )
            if request.POST.get("save_scope") == "memo":
                request.session["manning_memo_saved"] = session.pk
                return redirect("manning:area_bulk_edit", session_id=session.id)

            for idx, area_id in enumerate(area_ids):
                area = _get_area_or_404(request, area_id, session=session)
                if str(area_id) in delete_ids:
                    area.delete()
                    continue

                area.name = (area_names[idx] or "").strip()
                area.position = (
                    area_positions[idx] if idx < len(area_positions) else area.position
                )
                if idx < len(area_orders):
                    try:
                        area.ordering = int(area_orders[idx])
                    except (TypeError, ValueError):
                        pass
                if not area.name:
                    errors.append("구역 이름은 비워둘 수 없습니다.")
                else:
                    area.save()

                names = []
                if idx < len(area_workers):
                    names = [
                        name.strip()
                        for name in area_workers[idx].split(",")
                        if name.strip()
                    ]

                existing = {
                    manning.worker_name: manning for manning in area.manning_set.all()
                }
                desired = set(names)
                for name, manning_obj in existing.items():
                    if name not in desired:
                        manning_obj.delete()
                for name in names:
                    if name not in existing:
                        Manning.objects.create(
                            area=area,
                            worker_name=name,
                            hours=0,
                        )

            for idx, new_name in enumerate(new_names):
                if not new_name.strip():
                    continue
                position = (
                    new_positions[idx]
                    if idx < len(new_positions)
                    else SessionArea.POSITION_LEFT
                )
                ordering = 0
                if idx < len(new_orders):
                    try:
                        ordering = int(new_orders[idx])
                    except (TypeError, ValueError):
                        ordering = 0
                area = SessionArea.objects.create(
                    session=session,
                    name=new_name.strip(),
                    position=position,
                    ordering=ordering,
                )
                workers_text = new_workers[idx] if idx < len(new_workers) else ""
                worker_list = [
                    name.strip() for name in workers_text.split(",") if name.strip()
                ]
                for name in worker_list:
                    Manning.objects.create(area=area, worker_name=name, hours=0)

        if errors:
            messages.error(request, "수정 중 일부 문제가 발생했습니다.")
        if request.POST.get("next") == "edit":
            return redirect("manning:area_bulk_edit", session_id=session.id)
        return redirect("manning:manning_dashboard", session_id=session.id)


class WorkerDirectoryUpdateView(ManningSessionRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, session_id, *args, **kwargs):
        workplace = _get_current_workplace(request)
        session, redirect_response = _get_editable_session_or_redirect(
            request,
            session_id,
        )
        if redirect_response:
            return JsonResponse(
                {
                    "status": "error",
                    "message": "현재 선택한 근무지에서는 이 세션을 편집할 수 없습니다.",
                },
                status=403,
            )

        try:
            payload = json.loads(request.body.decode("utf-8"))
        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "Invalid payload"},
                status=400,
            )

        raw_names = payload.get("worker_names")
        if not isinstance(raw_names, list):
            return JsonResponse(
                {"status": "error", "message": "Invalid worker list"},
                status=400,
            )

        cleaned = []
        seen = set()

        for raw in raw_names:
            name = (raw or "").strip()
            if not name:
                continue

            key = name.lower()
            if key in seen:
                continue

            cleaned.append(name)
            seen.add(key)

        with transaction.atomic():
            existing = set(
                WorkerDirectory.objects.filter(session=session).values_list(
                    "name", flat=True
                )
            )
            desired = set(cleaned)

            WorkerDirectory.objects.filter(session=session).exclude(
                name__in=desired
            ).delete()

            WorkerDirectory.objects.bulk_create(
                [
                    WorkerDirectory(session=session, name=name)
                    for name in cleaned
                    if name not in existing
                ],
                ignore_conflicts=True,
            )

        return JsonResponse({"status": "success", "worker_names": cleaned})


def custom_404(request, exception=None):
    return render(request, "manhour/404_page/404.html", status=404)
