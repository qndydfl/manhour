import json
import logging
import math
import re
from datetime import date, timedelta
from uuid import uuid4
import requests

logger = logging.getLogger(__name__)

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login as auth_login
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q, Count, Max, Case, When, Sum, FloatField, F
from django.db.models.functions import Coalesce
from django.forms import modelformset_factory
from django.http import JsonResponse
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse_lazy, reverse
from django.utils import timezone
from django.views import View
from django.views.generic import (
    TemplateView,
    ListView,
    DeleteView,
    DetailView,
)
from django.views.decorators.http import require_POST
from manhour.utils import ScheduleCalculator, format_min_to_time, get_adjusted_min
from .models import (
    AppSetting,
    Assignment,
    DefaultWorkerDirectory,
    GibunPriority,
    MaintenanceTeam,
    TaskMaster,
    WorkItem,
    WorkSession,
    Worker,
    Workplace,
)
from .workplaces import (
    get_workplace_choices,
    get_workplace_label_map,
    normalize_workplace,
    rename_workplace_code,
    ensure_default_workplaces,
)
from .forms import (
    WorkItemForm,
    TaskMasterForm,
)
from .services import run_auto_assign, refresh_worker_totals, run_sync_schedule
from .shift_rotation import (
    get_operational_work_date,
    get_rotation_status,
    get_rotation_status_label,
)

# -----------------------------------------------------------
# 공용 헬퍼 함수
# -----------------------------------------------------------
KANBI_WO = "간비"
DIRECT_WO = "DIRECT"

WORKPLACE_SESSION_KEY = "workplace"
WORKPLACE_LABEL_SESSION_KEY = "workplace_label"

TASKMASTER_RETENTION_HOURS = 12
DEFAULT_HISTORY_VISIBILITY_HOURS = 24
DEFAULT_AUTO_ARCHIVE_HOURS = 12
DEFAULT_WORKER_LIMIT_MH = 9.0

CHECKWX_CACHE_KEY = "checkwx:metar:v2"


def set_workplace_in_session(request, workplace: str | None) -> str:
    normalized = normalize_workplace(workplace)
    if not normalized:
        request.session.pop(WORKPLACE_SESSION_KEY, None)
        request.session.pop(WORKPLACE_LABEL_SESSION_KEY, None)
        return ""
    request.session[WORKPLACE_SESSION_KEY] = normalized
    request.session[WORKPLACE_LABEL_SESSION_KEY] = get_workplace_label_map(
        include_inactive=True
    ).get(normalized, normalized)
    return normalized


def get_current_workplace(request) -> str:
    current = request.session.get(WORKPLACE_SESSION_KEY)
    normalized = normalize_workplace(current)
    if not normalized:
        return ""
    return set_workplace_in_session(request, normalized)


class WorkplaceScopedQuerysetMixin:
    """현재 로그인 그룹의 데이터만 조회하는 공통 필터."""

    def get_queryset(self):
        workplace = get_current_workplace(self.request)
        return super().get_queryset().filter(site=workplace)


def get_session_or_404(request, session_id: int, **kwargs):
    workplace = get_current_workplace(request)
    if "is_active" not in kwargs:
        kwargs["is_active"] = True
    return get_object_or_404(
        WorkSession,
        id=session_id,
        site=workplace,
        **kwargs,
    )


def get_session_any_status_or_404(request, session_id: int):
    workplace = get_current_workplace(request)
    return get_object_or_404(
        WorkSession,
        id=session_id,
        site=workplace,
    )


def purge_expired_taskmasters():
    cutoff = timezone.now() - timedelta(hours=get_taskmaster_retention_hours())
    TaskMaster.objects.filter(created_at__lt=cutoff).delete()


def get_taskmaster_retention_hours() -> int:
    value = (
        AppSetting.objects.filter(key="taskmaster_retention_hours", site="")
        .values_list("int_value", flat=True)
        .first()
    )
    try:
        return int(value) if value else TASKMASTER_RETENTION_HOURS
    except (TypeError, ValueError):
        return TASKMASTER_RETENTION_HOURS


def get_auto_archive_hours() -> int:
    value = (
        AppSetting.objects.filter(key="auto_archive_hours", site="")
        .values_list("int_value", flat=True)
        .first()
    )
    try:
        return int(value) if value else DEFAULT_AUTO_ARCHIVE_HOURS
    except (TypeError, ValueError):
        return DEFAULT_AUTO_ARCHIVE_HOURS


def get_history_visibility_hours() -> int:
    value = (
        AppSetting.objects.filter(key="history_visibility_hours", site="")
        .values_list("int_value", flat=True)
        .first()
    )
    try:
        return int(value) if value else DEFAULT_HISTORY_VISIBILITY_HOURS
    except (TypeError, ValueError):
        return DEFAULT_HISTORY_VISIBILITY_HOURS


def get_default_worker_limit_mh(workplace: str) -> float:
    value = (
        AppSetting.objects.filter(
            key="default_worker_limit_mh_tenths",
            site=workplace,
        )
        .values_list("int_value", flat=True)
        .first()
    )
    try:
        return (int(value) / 10.0) if value is not None else DEFAULT_WORKER_LIMIT_MH
    except (TypeError, ValueError):
        return DEFAULT_WORKER_LIMIT_MH


def auto_archive_expired_sessions(workplace: str) -> None:
    cutoff = timezone.now() - timedelta(hours=get_auto_archive_hours())
    WorkSession.objects.filter(
        is_active=True,
        site=workplace,
        created_at__lt=cutoff,
    ).update(is_active=False, finished_at=timezone.now())


def get_or_create_common_item(session, wo: str) -> WorkItem:
    defaults = {
        "gibun_input": "COMMON",
        "op": "",
        "description": "공용 항목",
        "work_mh": 0.0,
        "is_manual": True,
        "ordering": 0,
    }

    if wo == KANBI_WO:
        defaults["description"] = "간접비용/휴식(공용)"
    elif wo == DIRECT_WO:
        defaults["description"] = "직접 입력(공용)"

    item, _ = WorkItem.objects.get_or_create(
        session=session, work_order=wo, defaults=defaults
    )
    return item


class SimpleLoginRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if not request.session.get("is_authenticated"):
            return redirect("manhour:login")
        workplace = get_current_workplace(request)
        if not workplace:
            messages.error(request, "근무지를 선택해주세요.")
            return redirect("manhour:login")
        auto_archive_expired_sessions(workplace)
        return super().dispatch(request, *args, **kwargs)


def is_admin_request(request) -> bool:
    return request.session.get("user_role") == "admin" or request.user.is_superuser


class SimpleAdminRequiredMixin(SimpleLoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not is_admin_request(request):
            messages.error(request, "관리자 권한이 필요합니다.")
            return redirect("manhour:index")
        return super().dispatch(request, *args, **kwargs)


class AdminEntryView(SimpleAdminRequiredMixin, View):
    """Bridge the simple admin session to Django's admin authentication."""

    def get(self, request):
        if request.user.is_authenticated and request.user.is_staff:
            return redirect("admin:index")

        user_model = get_user_model()
        admin_user = (
            user_model.objects.filter(is_active=True, is_staff=True)
            .order_by("-is_superuser", "pk")
            .first()
        )
        if admin_user is None:
            messages.error(
                request,
                "활성화된 Django 관리자 계정이 없습니다.",
            )
            return redirect("manhour:index")

        auth_login(
            request,
            admin_user,
            backend="django.contrib.auth.backends.ModelBackend",
        )
        return redirect("admin:index")


class SimpleLoginView(View):
    @staticmethod
    def workplace_context(current_workplace=""):
        ensure_default_workplaces()
        options = list(Workplace.objects.filter(is_active=True).select_related("team"))
        teams = {item.team_id: item.team.name for item in options if item.team_id}
        if any(not item.team_id for item in options):
            teams[0] = "팀 미지정"
        return {
            "workplace_options": options,
            "team_options": sorted(teams.items(), key=lambda item: (not item[0], item[1])),
            "current_workplace": current_workplace,
        }

    def get(self, request):
        if request.session.get("is_authenticated"):
            return redirect("manhour:index")
        request.session.pop(WORKPLACE_SESSION_KEY, None)
        request.session.pop(WORKPLACE_LABEL_SESSION_KEY, None)
        current_workplace = ""
        return render(
            request,
            "manhour/login.html",
            self.workplace_context(current_workplace),
        )

    def post(self, request):
        password = request.POST.get("password")
        workplace = request.POST.get("workplace") or ""

        team = request.POST.get("team")
        group = Workplace.objects.filter(code=workplace, is_active=True).first()
        if not group or (team is not None and team != str(group.team_id or 0)):
            messages.error(request, "팀과 근무지 그룹을 다시 선택해주세요.")
            return render(
                request,
                "manhour/login.html",
                self.workplace_context(),
            )

        if password == settings.SIMPLE_PASSWORD_ADMIN:
            request.session["is_authenticated"] = True
            request.session["user_role"] = "admin"
            set_workplace_in_session(request, workplace)
            return redirect("manhour:index")

        elif password == settings.SIMPLE_PASSWORD_USER:
            request.session["is_authenticated"] = True
            request.session["user_role"] = "user"
            set_workplace_in_session(request, workplace)
            return redirect("manhour:index")

        else:
            messages.error(request, "비밀번호가 올바르지 않습니다.")
            return render(
                request,
                "manhour/login.html",
                self.workplace_context(workplace),
            )


class SimpleLogoutView(View):
    def get(self, request):
        request.session.flush()
        return redirect("manhour:login")


class ChangeWorkplaceView(SimpleLoginRequiredMixin, View):
    def post(self, request):
        workplace = request.POST.get("workplace")
        set_workplace_in_session(request, workplace)
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        return redirect(next_url or "manhour:index")


class MasterDataBaseMixin:
    """
    Master Data 관련 공통 queryset / count 로직
    """

    def get_master_data_queryset(self):
        # 데이터 관리 페이지 기준과 동일하게 맞추는 것이 핵심
        workplace = get_current_workplace(self.request)
        if not workplace:
            return TaskMaster.objects.none()
        return TaskMaster.objects.filter(site=workplace)

    def get_master_data_count(self):
        return self.get_master_data_queryset().count()


class IndexView(SimpleLoginRequiredMixin, MasterDataBaseMixin, TemplateView):
    template_name = "manhour/index.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        workplace = get_current_workplace(self.request)
        today = get_operational_work_date()
        workplace_record = Workplace.objects.select_related("team").filter(code=workplace).first()
        context["current_team_name"] = (
            workplace_record.team.name if workplace_record and workplace_record.team_id else ""
        )
        if self.request.session.get("user_role") == "admin":
            groups_by_team = {}
            for group in Workplace.objects.filter(is_active=True).select_related("team"):
                team_name = group.team.name if group.team_id else "팀 미지정"
                groups_by_team.setdefault(team_name, []).append(group)
            context["portal_workplace_groups"] = sorted(
                groups_by_team.items(), key=lambda item: (item[0] == "팀 미지정", item[0])
            )
        today_schedule_status = get_rotation_status(workplace_record, today)

        # 활성 세션 통계
        active_qs = WorkSession.objects.filter(is_active=True, site=workplace)
        active_count = active_qs.count()

        history_cutoff = timezone.now() - timedelta(
            hours=get_history_visibility_hours()
        )
        history_count = (
            WorkSession.objects.filter(is_active=False, site=workplace)
            .filter(
                Q(finished_at__gte=history_cutoff)
                | Q(finished_at__isnull=True, created_at__gte=history_cutoff)
            )
            .count()
        )

        master_data_count = self.get_master_data_count()

        context.update(
            {
                "today": today,
                "today_schedule_status": today_schedule_status,
                "today_schedule_status_label": get_rotation_status_label(
                    today_schedule_status
                ),
                "active_count": active_count,
                "day_count": active_qs.filter(shift_type="DAY").count(),
                "night_count": active_qs.filter(shift_type="NIGHT").count(),
                "history_count": history_count,
                "master_data_count": master_data_count,
            }
        )
        return context


class SettingsView(SimpleLoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if (
            request.session.get("user_role") != "admin"
            and not request.user.is_superuser
        ):
            messages.error(request, "관리자 권한이 필요합니다.")
            return redirect("manhour:index")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        workplace = get_current_workplace(request)
        default_worker_names = list(
            DefaultWorkerDirectory.objects.filter(site=workplace)
            .values_list("name", flat=True)
            .order_by("name", "id")
        )
        default_worker_count = len(default_worker_names)
        ensure_default_workplaces()
        workplaces = list(
            Workplace.objects.select_related("team").order_by(
                F("team__name").asc(nulls_last=True), "sort_order", "id"
            )
        )
        today = timezone.localdate()
        for workplace_item in workplaces:
            status = get_rotation_status(workplace_item, today)
            workplace_item.today_rotation_status = status
            workplace_item.today_rotation_status_label = (
                get_rotation_status_label(status) if status else "자동 설정 안 함"
            )
        rotation_groups = {}
        for item in workplaces:
            if not item.is_active or not item.today_rotation_status:
                continue
            # Retain code-based grouping only for workplaces without a team.
            group_key = (
                ("team", item.team_id)
                if item.team_id is not None
                else ("legacy", item.display_code.rsplit("-", 1)[0])
            )
            rotation_groups.setdefault(group_key, []).append(item.today_rotation_status)
        rotation_status_conflict = any(
            len(statuses) >= 3 and len(statuses) != len(set(statuses))
            for statuses in rotation_groups.values()
        )
        if rotation_status_conflict:
            messages.warning(
                request,
                "같은 팀 또는 팀 미지정 근무지 그룹에서 오늘의 교대 상태가 중복됩니다. "
                "해당 그룹의 3개 근무지에 같은 기준일을 사용하고 "
                "주간 시작·야간 시작·야퇴 시작을 각각 한 번씩 지정해 주세요.",
            )
        return render(
            request,
            "manhour/settings.html",
            {
                "auto_archive_hours": get_auto_archive_hours(),
                "history_visibility_hours": get_history_visibility_hours(),
                "taskmaster_retention_hours": get_taskmaster_retention_hours(),
                "default_worker_limit_mh": get_default_worker_limit_mh(workplace),
                "default_worker_names": ", ".join(default_worker_names),
                "default_worker_count": default_worker_count,
                "workplaces": workplaces,
                "maintenance_teams": MaintenanceTeam.objects.all(),
                "rotation_pattern_choices": Workplace.ROTATION_PATTERN_CHOICES,
                "today": today,
                "rotation_status_conflict": rotation_status_conflict,
            },
        )

    def post(self, request):
        ensure_default_workplaces()
        action = (request.POST.get("action") or "").strip()
        if action in {"team_add", "team_update"}:
            name = request.POST.get("team_name", "").strip()
            team_id = request.POST.get("team_id", "")
            team = (MaintenanceTeam.objects.filter(pk=team_id).first()
                    if team_id.isascii() and team_id.isdecimal() and len(team_id) <= 18 else None)
            if not name or len(name) > 100 or (action == "team_update" and not team):
                messages.error(request, "올바른 팀 이름을 입력해주세요.")
            elif action == "team_add":
                _, created = MaintenanceTeam.objects.get_or_create(name=name)
                if not created:
                    messages.error(request, "이미 등록된 팀 이름입니다.")
            elif MaintenanceTeam.objects.exclude(pk=team.pk).filter(name=name).exists():
                messages.error(request, "이미 등록된 팀 이름입니다.")
            else:
                team.name = name
                team.save(update_fields=["name"])
            return redirect("manhour:settings")

        if action.startswith("workplace_"):
            team_id = request.POST.get("team_id")
            selected_team = None
            if team_id and action in {"workplace_add", "workplace_update"}:
                if team_id.isascii() and team_id.isdecimal() and len(team_id) <= 18:
                    selected_team = MaintenanceTeam.objects.filter(pk=team_id).first()
                if not selected_team:
                    messages.error(request, "등록된 팀을 선택해주세요.")
                    return redirect("manhour:settings")
            code = (request.POST.get("code") or "").strip()
            label = (request.POST.get("label") or "").strip()
            if action in {"workplace_add", "workplace_update"} and len(code) > 50:
                messages.error(request, "근무지 코드는 50자 이하로 입력해주세요.")
                return redirect("manhour:settings")

            def duplicate_code(team, exclude_id=None):
                return Workplace.objects.filter(team=team).exclude(pk=exclude_id).filter(
                    Q(group_code=code) | Q(group_code="", code=code)
                ).exists()

            raw_sort_order = (request.POST.get("sort_order") or "").strip()
            is_active = request.POST.get("is_active") == "1"
            rotation_pattern = (request.POST.get("rotation_pattern") or "").strip()
            raw_rotation_anchor_date = (
                request.POST.get("rotation_anchor_date") or ""
            ).strip()
            if request.POST.get("rotation_anchor_mode") == "today":
                raw_rotation_anchor_date = timezone.localdate().isoformat()
            sort_order = 0
            if raw_sort_order:
                try:
                    sort_order = int(raw_sort_order)
                except ValueError:
                    sort_order = 0

            rotation_anchor_date = None
            valid_rotation_patterns = {
                value for value, _label in Workplace.ROTATION_PATTERN_CHOICES
            }
            if rotation_pattern or raw_rotation_anchor_date:
                if (
                    rotation_pattern not in valid_rotation_patterns
                    or not raw_rotation_anchor_date
                ):
                    messages.error(
                        request,
                        "교대 기준일과 시작 패턴을 모두 선택해주세요.",
                    )
                    return redirect("manhour:settings")
                try:
                    rotation_anchor_date = date.fromisoformat(raw_rotation_anchor_date)
                except ValueError:
                    messages.error(request, "올바른 교대 기준일을 입력해주세요.")
                    return redirect("manhour:settings")

            if action == "workplace_add":
                if not code or not label:
                    messages.error(request, "근무지 코드와 표시 이름을 입력해주세요.")
                    return redirect("manhour:settings")
                if duplicate_code(selected_team):
                    messages.error(request, "같은 소속팀에 이미 등록된 근무지 코드입니다.")
                    return redirect("manhour:settings")
                # Keep the site key globally unique: sessions and master data use it.
                scoped_code = selected_team is not None or Workplace.objects.filter(code=code).exists()
                Workplace.objects.create(
                    code=f"site-{uuid4().hex}" if scoped_code else code,
                    group_code=code if scoped_code else "",
                    label=label,
                    team=selected_team,
                    sort_order=sort_order,
                    is_active=is_active,
                    rotation_anchor_date=rotation_anchor_date,
                    rotation_pattern=rotation_pattern,
                )
                return redirect("manhour:settings")

            workplace_id = request.POST.get("workplace_id")
            if not workplace_id:
                messages.error(request, "근무지를 찾을 수 없습니다.")
                return redirect("manhour:settings")

            workplace = Workplace.objects.filter(id=workplace_id).first()
            if not workplace:
                messages.error(request, "근무지를 찾을 수 없습니다.")
                return redirect("manhour:settings")

            if action == "workplace_delete":
                deleted_code = workplace.code
                workplace.delete()
                if request.session.get(WORKPLACE_SESSION_KEY) == deleted_code:
                    request.session.pop(WORKPLACE_SESSION_KEY, None)
                    request.session.pop(WORKPLACE_LABEL_SESSION_KEY, None)
                return redirect("manhour:settings")

            if action == "workplace_update":
                if not code or not label:
                    messages.error(request, "근무지 코드와 표시 이름을 입력해주세요.")
                    return redirect("manhour:settings")
                target_team = selected_team if team_id is not None else workplace.team
                if duplicate_code(target_team, workplace.pk):
                    messages.error(request, "같은 소속팀에 이미 등록된 근무지 코드입니다.")
                    return redirect("manhour:settings")
                old_code = workplace.code
                current_workplace = request.session.get(WORKPLACE_SESSION_KEY)
                workplace.label = label
                if (
                    workplace.group_code
                    or target_team is not None
                    or Workplace.objects.exclude(pk=workplace.pk).filter(code=code).exists()
                ):
                    workplace.group_code = code if code != old_code else ""
                else:
                    workplace.code = code
                workplace.sort_order = sort_order
                workplace.is_active = is_active
                workplace.rotation_anchor_date = rotation_anchor_date
                workplace.rotation_pattern = rotation_pattern
                if team_id is not None:
                    workplace.team = selected_team
                workplace.save(
                    update_fields=[
                        "code",
                        "group_code",
                        "label",
                        "sort_order",
                        "is_active",
                        "rotation_anchor_date",
                        "rotation_pattern",
                        "team",
                    ]
                )
                if old_code != workplace.code:
                    rename_workplace_code(old_code, workplace.code)
                if current_workplace:
                    current_key = current_workplace.casefold()
                    old_key = old_code.casefold()
                    new_key = workplace.code.casefold()
                    if current_key in {old_key, new_key}:
                        set_workplace_in_session(request, workplace.code)
                return redirect("manhour:settings")

        raw_hours = request.POST.get("auto_archive_hours", "").strip()
        raw_history = request.POST.get("history_visibility_hours", "").strip()
        raw_taskmaster_retention = request.POST.get(
            "taskmaster_retention_hours", ""
        ).strip()
        raw_default_limit = request.POST.get("default_worker_limit_mh", "").strip()
        raw_default_workers = request.POST.get("default_worker_names", "")
        workplace = get_current_workplace(request)
        if not workplace:
            messages.error(request, "근무지를 선택해주세요.")
            return redirect("manhour:settings")
        try:
            hours = int(raw_hours)
            if hours <= 0:
                raise ValueError("hours must be positive")
            history_hours = int(raw_history)
            if history_hours <= 0:
                raise ValueError("history hours must be positive")
            taskmaster_retention = int(raw_taskmaster_retention)
            if taskmaster_retention <= 0:
                raise ValueError("taskmaster retention must be positive")
            default_limit = float(raw_default_limit)
            if default_limit <= 0:
                raise ValueError("default limit must be positive")
        except ValueError:
            messages.error(request, "유효한 시간(양의 정수)을 입력해주세요.")
            return redirect("manhour:settings")

        AppSetting.objects.update_or_create(
            key="auto_archive_hours",
            site="",
            defaults={"int_value": hours},
        )
        AppSetting.objects.update_or_create(
            key="history_visibility_hours",
            site="",
            defaults={"int_value": history_hours},
        )
        AppSetting.objects.update_or_create(
            key="taskmaster_retention_hours",
            site="",
            defaults={"int_value": taskmaster_retention},
        )
        AppSetting.objects.update_or_create(
            key="default_worker_limit_mh_tenths",
            site=workplace,
            defaults={"int_value": int(round(default_limit * 10))},
        )
        normalized_default_workers = raw_default_workers.replace("\r", "").replace(
            "\n", ","
        )
        default_worker_list = [
            name.strip()
            for name in normalized_default_workers.split(",")
            if name.strip()
        ]
        seen = set()
        default_worker_list = [
            name for name in default_worker_list if not (name in seen or seen.add(name))
        ]
        with transaction.atomic():
            existing = set(
                DefaultWorkerDirectory.objects.filter(site=workplace).values_list(
                    "name", flat=True
                )
            )
            desired = set(default_worker_list)
            DefaultWorkerDirectory.objects.filter(site=workplace).exclude(
                name__in=desired
            ).delete()
            DefaultWorkerDirectory.objects.bulk_create(
                [
                    DefaultWorkerDirectory(site=workplace, name=name)
                    for name in default_worker_list
                    if name not in existing
                ],
                ignore_conflicts=True,
            )
        Worker.objects.filter(session__site=workplace).update(limit_mh=default_limit)
        return redirect("manhour:index")


class SessionListView(SimpleLoginRequiredMixin, ListView):
    model = WorkSession
    template_name = "manhour/session_list.html"
    context_object_name = "active_sessions"

    def get_queryset(self):
        workplace = get_current_workplace(self.request)
        return (
            WorkSession.objects.filter(is_active=True, site=workplace)
            .annotate(
                worker_count=Count("worker", distinct=True),
                item_count=Count(
                    "workitem", filter=~Q(workitem__work_order="간비"), distinct=True
                ),
                total_mh=Coalesce(
                    Sum("workitem__work_mh", filter=~Q(workitem__work_order="간비")),
                    0.0,
                    output_field=FloatField(),
                ),
            )
            .order_by("-created_at")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_count"] = self.object_list.count()
        context["auto_archive_hours"] = get_auto_archive_hours()
        return context


class CreateSessionView(SimpleLoginRequiredMixin, View):
    def get(self, request):
        slot_name = request.GET.get("slot", "")
        work_date = get_operational_work_date()
        workplace_code = get_current_workplace(request)
        workplace = Workplace.objects.filter(code=workplace_code).first()
        schedule_status = get_rotation_status(workplace, work_date)
        return render(
            request,
            "manhour/create_session.html",
            # navbar
            {
                "slot": slot_name,
                "work_date": work_date,
                "schedule_status": schedule_status,
                "schedule_status_label": get_rotation_status_label(schedule_status),
                "auto_shift_type": (
                    schedule_status
                    if schedule_status
                    in {WorkSession.SCHEDULE_DAY, WorkSession.SCHEDULE_NIGHT}
                    else ""
                ),
                "is_post_night": (schedule_status == WorkSession.SCHEDULE_POST_NIGHT),
            },
        )

    def post(self, request):
        session_name = request.POST.get("session_name", "").strip()
        worker_names = request.POST.get("worker_names", "")
        gibun_input = request.POST.get("gibun_input", "")
        workplace = get_current_workplace(request)
        work_date = get_operational_work_date()
        workplace_record = Workplace.objects.filter(code=workplace).first()
        schedule_status = get_rotation_status(workplace_record, work_date)

        if schedule_status == WorkSession.SCHEDULE_POST_NIGHT:
            messages.error(
                request,
                "오늘은 야퇴 일정이므로 작업 세션을 생성할 수 없습니다.",
            )
            return redirect("manhour:create_session")

        if schedule_status in {
            WorkSession.SCHEDULE_DAY,
            WorkSession.SCHEDULE_NIGHT,
        }:
            shift_type = schedule_status
        else:
            shift_type = request.POST.get("shift_type", "")
            if shift_type not in {WorkSession.SHIFT_DAY, WorkSession.SHIFT_NIGHT}:
                messages.error(request, "근무 형태를 선택해주세요.")
                return redirect("manhour:create_session")

        if not session_name:
            session_name = "Session (이름 없음)"

        final_name = session_name
        cnt = 1
        while WorkSession.objects.filter(
            name=final_name, is_active=True, site=workplace
        ).exists():
            cnt += 1
            final_name = f"{session_name} ({cnt})"

        with transaction.atomic():
            session = WorkSession.objects.create(
                name=final_name,
                shift_type=shift_type,
                work_date=work_date,
                schedule_status=schedule_status,
                is_active=True,
                site=workplace,
                items_use_global_order=False,
            )

            # -------------------------------------------------------------
            # 1. 작업자 등록 (순서 보장)
            # -------------------------------------------------------------
            lines = worker_names.splitlines()
            seen_names = set()

            default_limit_mh = get_default_worker_limit_mh(workplace)

            for line in lines:
                # 쉼표, 탭, 공백 등으로 이름 분리
                names = re.split(r"[,\t/;|\s]+", line)
                names = [n.strip() for n in names if n.strip()]

                for name in names:
                    normalized_name = name.casefold()
                    if normalized_name not in seen_names:
                        # 팀 정보 없이 이름만 저장 -> 입력 순서(ID)대로 저장됨
                        Worker.objects.create(
                            session=session,
                            name=name,
                            limit_mh=default_limit_mh,
                        )
                        seen_names.add(normalized_name)

            # -------------------------------------------------------------
            # 2. 기번 및 마스터 데이터 저장
            # -------------------------------------------------------------
            if gibun_input:
                raw_gibuns = re.split(r"[,\s]+", gibun_input)
                raw_gibuns = [g.strip() for g in raw_gibuns if g.strip()]

                for idx, gibun in enumerate(raw_gibuns, start=1):
                    # GibunPriority는 입력 순서를 기억합니다.
                    GibunPriority.objects.create(
                        session=session, gibun=gibun, order=idx
                    )

                    masters = TaskMaster.objects.filter(
                        gibun_code=gibun, site=workplace
                    )
                    if masters.exists():
                        for tm in masters:
                            WorkItem.objects.create(
                                session=session,
                                task_master=tm,
                                gibun_input=gibun,
                                model_type=tm.gibun_code,
                                work_order=tm.work_order,
                                op=tm.op,
                                description=tm.description,
                                work_mh=tm.default_mh,
                            )
                    else:
                        WorkItem.objects.create(
                            session=session,
                            gibun_input=gibun,
                            model_type=gibun,
                            work_order="정보 없음",
                            description="마스터 데이터가 없습니다.",
                            work_mh=0.0,
                        )

        run_sync_schedule(session.id)

        return redirect("manhour:session_list")


class EditSessionView(SimpleLoginRequiredMixin, View):
    # 세션 정보 및 작업자 명단 수정
    def get(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)
        worker_names = "\n".join(
            [w.name for w in session.worker_set.all().order_by("name")]
        )
        return render(
            request,
            "manhour/edit_session.html",
            {
                "session": session,
                "worker_names_str": worker_names,
            },
        )

    def post(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)
        submit_intent = (request.POST.get("submit_intent") or "").strip()

        session_name = request.POST.get("session_name")
        if session_name:
            session.name = session_name
            session.save()

        worker_names = request.POST.get("worker_names", "")

        # [수정된 부분] 쉼표(,)를 줄바꿈(\n)으로 먼저 변경해야 합니다!
        normalized_str = worker_names.replace(",", "\n").replace("\r", "")

        # 그 다음 줄바꿈 기준으로 쪼개고 공백 제거
        raw_names = [n.strip() for n in normalized_str.split("\n") if n.strip()]

        # 중복 제거: 대소문자만 다른 이름도 같은 작업자로 처리
        new_names = []
        seen_names = set()
        for name in raw_names:
            normalized_name = name.casefold()
            if normalized_name in seen_names:
                continue
            seen_names.add(normalized_name)
            new_names.append(name)

        workers_to_delete = session.worker_set.exclude(name__in=new_names)

        if workers_to_delete.exists():
            affected_items = WorkItem.objects.filter(
                session=session, assignments__worker__in=workers_to_delete
            ).distinct()
            # 삭제되는 작업자가 포함된 아이템은 자동 배정 대상으로 전환
            affected_items.update(is_manual=False)

        workers_to_delete.delete()

        # 신규 작업자 추가 (이미 있는 사람은 건너뜀)
        default_limit_mh = get_default_worker_limit_mh(get_current_workplace(request))
        existing_names = session.worker_set.values_list("name", flat=True)
        for name in new_names:
            if name not in existing_names:
                Worker.objects.create(
                    session=session,
                    name=name,
                    limit_mh=default_limit_mh,
                )

        adjusted_mh_map = request.session.get(f"adjusted_mh_map_{session.id}", {})
        run_auto_assign(session.id, adjusted_mh_map)
        run_sync_schedule(session.id)
        refresh_worker_totals(session)

        return redirect("manhour:result_view", session_id=session.id)


class ResultView(WorkplaceScopedQuerysetMixin, SimpleLoginRequiredMixin, DetailView):
    model = WorkSession
    template_name = "manhour/result_view.html"
    context_object_name = "session"
    pk_url_kwarg = "session_id"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        session = self.object

        # 1. 화면에 들어올 때마다 최신 M/H 합계 갱신 (데이터 불일치 방지)
        refresh_worker_totals(session)

        filter_worker = self.request.GET.get("worker")

        # 2. 우선순위 맵핑 준비 (대문자 기준 통일)
        gibun_priorities = GibunPriority.objects.filter(session=session)
        prio_map = {
            (gp.gibun or "").strip().upper(): gp.order for gp in gibun_priorities
        }

        # 3. 아이템 조회 (Assignment와 Worker를 미리 가져옴 - Prefetch)
        items_qs = session.workitem_set.all().prefetch_related("assignments__worker")

        if filter_worker:
            items_qs = items_qs.filter(
                assignments__worker__name=filter_worker
            ).distinct()

        # [핵심 수정] 템플릿에서 쉽게 쓰도록 Python 단에서 이름 합치기 처리
        items = list(items_qs)
        if session.items_use_global_order:
            items.sort(key=lambda item: (int(item.ordering or 0), item.id))
        else:
            items.sort(
                key=lambda item: (
                    prio_map.get(
                        (item.gibun_input or "").strip().upper(),
                        999,
                    ),
                    int(item.ordering or 0),
                    item.id,
                )
            )
        # 조정값 복원
        adjusted_mh_map = self.request.session.get(f"adjusted_mh_map_{session.id}", {})
        adjusted_mh_list = self.request.session.get(f"adjusted_mh_{session.id}")
        for idx, item in enumerate(items):
            assigns = item.assignments.all()
            if assigns:
                names = list(set([a.worker.name for a in assigns if a.worker]))
                names.sort()
                item.assigned_names_str = ", ".join(names)
            else:
                item.assigned_names_str = ""
            # 조정값이 있으면 그 값, 없으면 원래값
            adj_raw = None
            if adjusted_mh_map and str(item.pk) in adjusted_mh_map:
                adj_raw = adjusted_mh_map[str(item.pk)]
            elif (
                adjusted_mh_list
                and idx < len(adjusted_mh_list)
                and adjusted_mh_list[idx].strip()
            ):
                adj_raw = adjusted_mh_list[idx]

            if adj_raw is not None:
                try:
                    item.adjusted_mh = float(adj_raw)
                except Exception:
                    item.adjusted_mh = item.work_mh
            elif item.adjusted_mh is not None:
                item.adjusted_mh = float(item.adjusted_mh)
            else:
                item.adjusted_mh = item.work_mh

        wo_total = sum(1 for item in items if item.work_order != KANBI_WO)

        strict_limit = bool(
            self.request.session.get(f"strict_limit_{session.id}", True)
        )
        unassigned_count = 0
        if strict_limit:
            for item in items:
                if item.work_order in [KANBI_WO, DIRECT_WO] or item.is_manual:
                    continue
                required_mh = float(item.adjusted_mh or 0.0)
                allocated_mh = sum(
                    float(a.allocated_mh or 0.0) for a in item.assignments.all()
                )
                if required_mh - allocated_mh > 0.01:
                    unassigned_count += 1

        context.update(
            {
                "workers": session.worker_set.all().order_by("name"),
                "items": items,
                "filter_worker": filter_worker or "",
                "wo_total": wo_total,
                "strict_limit": strict_limit,
                "unassigned_count": unassigned_count,
            }
        )
        return context

    def post(self, request, session_id):
        # 결과 화면에서 '자동 배정' 버튼 눌렀을 때
        adjusted_mh_map = request.session.get(f"adjusted_mh_map_{session_id}", {})
        run_auto_assign(session_id, adjusted_mh_map)
        run_sync_schedule(session_id)
        return redirect("manhour:result_view", session_id=session_id)


class ManageItemsView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)

        # ---------------------------------------------------------
        # 1. [정렬 로직] 기번 우선순위 -> 작업순서 -> 등록순서
        # ---------------------------------------------------------
        gibun_priorities = list(
            GibunPriority.objects.filter(session=session).order_by("order", "id")
        )
        all_items = list(WorkItem.objects.filter(session=session))
        if session.items_use_global_order:
            sorted_item_list = sorted(
                all_items,
                key=lambda item: (int(item.ordering or 0), item.id),
            )
        else:
            gibun_priority_map = {
                (gp.gibun or "").strip().upper(): gp.order
                for gp in gibun_priorities
            }
            sorted_item_list = sorted(
                all_items,
                key=lambda item: (
                    gibun_priority_map.get(
                        (item.gibun_input or "").strip().upper(),
                        999,
                    ),
                    int(item.ordering or 0),
                    item.id,
                ),
            )

        sorted_ids = [item.id for item in sorted_item_list]

        if sorted_ids:
            preserved_order = Case(
                *[When(pk=pk, then=pos) for pos, pk in enumerate(sorted_ids)]
            )
            queryset = WorkItem.objects.filter(pk__in=sorted_ids).order_by(
                preserved_order
            )
        else:
            queryset = WorkItem.objects.none()

        # ---------------------------------------------------------
        # 2. Formset 생성 및 초기값(이름) 설정
        # ---------------------------------------------------------
        ItemFormSet = modelformset_factory(
            WorkItem, form=WorkItemForm, extra=0, can_delete=True
        )
        formset = ItemFormSet(queryset=queryset)

        for form in formset:
            if form.instance.pk:
                assigns = form.instance.assignments.filter(is_fixed=True)
                if assigns.exists():
                    text_parts = []
                    for a in assigns:
                        mh_str = (
                            f"{int(a.allocated_mh)}"
                            if a.allocated_mh.is_integer()
                            else f"{a.allocated_mh}"
                        )
                        text_parts.append(f"{a.worker.name}: {mh_str}")
                    worker_names = ", ".join(text_parts)
                    form.initial["assigned_text"] = worker_names

        # ---------------------------------------------------------
        # 3. 화면 표시용 데이터 준비
        # ---------------------------------------------------------
        workers = session.worker_set.all().order_by("name")
        total_worker_count = workers.count()
        default_limit_mh = get_default_worker_limit_mh(session.site)
        worker_names_list = []
        worker_limit_rows = []
        for w in workers:
            limit_str = (
                f"{int(w.limit_mh)}" if w.limit_mh.is_integer() else f"{w.limit_mh}"
            )
            is_custom_limit = (
                abs(float(w.limit_mh or 0.0) - float(default_limit_mh)) > 0.01
            )
            worker_limit_rows.append(
                {
                    "name": w.name,
                    "limit": limit_str,
                    "is_custom": is_custom_limit,
                }
            )
            worker_names_list.append(f"{w.name}: {limit_str}")
        worker_names_str = ", ".join(worker_names_list)

        # --- 조정 % 및 조정값 복원 (세션에서) ---
        last_mh_percent = request.session.get(f"mh_percent_{session.id}")
        last_adjusted_mh_map = request.session.get(f"adjusted_mh_map_{session.id}", {})
        last_adjusted_custom_ids = request.session.get(
            f"adjusted_mh_custom_ids_{session.id}", []
        )
        last_adjusted_mh = request.session.get(f"adjusted_mh_{session.id}")
        strict_limit = True

        if last_adjusted_mh_map and isinstance(last_adjusted_mh_map, dict):
            for form in formset.forms:
                if form.instance.pk and str(form.instance.pk) in last_adjusted_mh_map:
                    form.initial["adjusted_mh"] = last_adjusted_mh_map[
                        str(form.instance.pk)
                    ]
            if str(last_mh_percent).strip() in ("", "0", "None"):
                last_mh_percent = "custom"
        elif (
            last_adjusted_mh
            and isinstance(last_adjusted_mh, list)
            and len(last_adjusted_mh) == len(formset.forms)
        ):
            for idx, form in enumerate(formset.forms):
                form.initial["adjusted_mh"] = last_adjusted_mh[idx]
        else:
            adjusted_ids = []
            for form in formset.forms:
                if form.instance.pk and form.instance.adjusted_mh is not None:
                    form.initial["adjusted_mh"] = form.instance.adjusted_mh
                    adjusted_ids.append(str(form.instance.pk))
            if adjusted_ids:
                last_mh_percent = "custom"
                last_adjusted_custom_ids = adjusted_ids

        return render(
            request,
            "manhour/manage_items.html",
            {
                "session": session,
                "formset": formset,
                "gibun_priorities": gibun_priorities,
                "worker_names_str": worker_names_str,
                "worker_limit_rows": worker_limit_rows,
                "non_common_count": WorkItem.objects.filter(session=session)
                .exclude(gibun_input="COMMON")
                .count(),
                "lastMhPercent": last_mh_percent,
                "lastAdjustedCustomIds": last_adjusted_custom_ids,
                "strict_limit": strict_limit,
                "total_worker_count": total_worker_count,
            },
        )

    def post(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)
        submit_intent = (request.POST.get("submit_intent") or "").strip()

        # ---------------------------------------------------------
        # 0. 기번 우선순위 업데이트 (prio_ 로 들어오는 값)
        # ---------------------------------------------------------
        for key, value in request.POST.items():
            if key.startswith("prio_"):
                try:
                    p_id = int(key.split("_")[1])
                    new_order = int(value)
                    gp = GibunPriority.objects.filter(id=p_id, session=session).first()
                    if gp and gp.order != new_order:
                        gp.order = new_order
                        gp.save()
                except ValueError:
                    continue

        # 조정 M/H 값이 넘어오면 work_mh에 반영
        mh_percent = request.POST.get("mh_percent", "0")
        custom_ids_raw = request.POST.get("adjusted_mh_custom_ids", "")

        ItemFormSet = modelformset_factory(
            WorkItem, form=WorkItemForm, extra=0, can_delete=True
        )
        qs = WorkItem.objects.filter(session=session)
        formset = ItemFormSet(request.POST, queryset=qs)

        # 세션에 저장 (ID 기준 맵 + 리스트)
        adjusted_mh_map = {}
        mh_adjusted_list = []
        for form in formset.forms:
            raw_val = (form.data.get(form.add_prefix("adjusted_mh")) or "").strip()
            mh_adjusted_list.append(raw_val)
            if not form.instance.pk:
                continue
            if raw_val != "":
                adjusted_mh_map[str(form.instance.pk)] = raw_val
        request.session[f"mh_percent_{session.id}"] = mh_percent
        request.session[f"adjusted_mh_{session.id}"] = mh_adjusted_list
        request.session[f"adjusted_mh_map_{session.id}"] = adjusted_mh_map
        request.session[f"adjusted_mh_custom_ids_{session.id}"] = [
            s for s in (custom_ids_raw.split(",") if custom_ids_raw else []) if s
        ]

        if not formset.is_valid():
            logger.warning("Manage item formset validation failed: %s", formset.errors)
            return redirect("manhour:manage_items", session_id=session.id)

        # ---------------------------------------------------------
        # 1. 저장 트랜잭션
        # ---------------------------------------------------------
        has_moved_row = False
        with transaction.atomic():

            # -----------------------------------------------------
            # (0) 근무 한도/명단 업데이트를 먼저 반영
            # -----------------------------------------------------
            worker_str = request.POST.get("worker_names_str", "")
            valid_names = set()
            default_limit_mh = get_default_worker_limit_mh(session.site)

            entries = re.split(r"[,\r\n]+", worker_str)
            before_names = set(
                Worker.objects.filter(session=session).values_list("name", flat=True)
            )

            for entry in entries:
                entry = entry.strip()
                if not entry:
                    continue

                # "이름: 시간" 파싱
                if ":" in entry:
                    parts = entry.split(":", 1)
                    name_part = parts[0].strip()
                    limit_part = parts[1].strip()
                    number_match = re.search(r"[-+]?\d+(?:\.\d+)?", limit_part)
                    if number_match:
                        limit_val = float(number_match.group(0))
                    else:
                        limit_val = default_limit_mh
                else:
                    name_part = entry
                    limit_val = default_limit_mh

                if name_part:
                    valid_names.add(name_part)
                    worker, created = Worker.objects.get_or_create(
                        session=session, name=name_part
                    )
                    if worker.limit_mh != limit_val:
                        worker.limit_mh = limit_val
                        worker.save(update_fields=["limit_mh"])

            workers_to_delete = Worker.objects.filter(session=session).exclude(
                name__in=valid_names
            )

            if workers_to_delete.exists():
                affected_items = WorkItem.objects.filter(
                    session=session,
                    assignments__worker__in=workers_to_delete,
                ).distinct()

                # 삭제되는 작업자가 포함된 아이템은 자동 배정 대상으로 전환
                affected_items.update(is_manual=False)

                workers_to_delete.delete()

            added_names = valid_names - before_names
            force_full_reassign = bool(added_names)
            if force_full_reassign:
                WorkItem.objects.filter(session=session).update(is_manual=False)
            # (1) 삭제 처리
            formset.save(commit=False)
            for obj in formset.deleted_objects:
                obj.delete()

            # (2) 수정/추가 처리
            for idx, form in enumerate(formset.forms):
                if form in formset.deleted_forms:
                    continue
                if not form.is_valid():
                    logger.warning(
                        "Manage item form validation failed (id=%s): %s",
                        form.instance.id,
                        form.errors,
                    )
                    continue

                instance = form.save(commit=False)
                if instance.pk and not instance.original_gibun:
                    db_row = (
                        WorkItem.objects.filter(pk=instance.pk)
                        .values("original_gibun", "gibun_input")
                        .first()
                    )
                    if db_row and not db_row["original_gibun"]:
                        instance.original_gibun = db_row["gibun_input"]
                if not instance.original_gibun and instance.gibun_input:
                    instance.original_gibun = instance.gibun_input

                # ordering은 화면의 드래그 순서를 위해 별도 hidden input으로
                # 전달되며 WorkItemForm 필드에는 포함되지 않습니다. 다른
                # 기번으로 이동한 행도 저장 후 같은 위치를 유지하도록 직접
                # 반영합니다.
                raw_ordering = (
                    form.data.get(form.add_prefix("ordering")) or ""
                ).strip()
                try:
                    instance.ordering = max(0, int(raw_ordering))
                except (TypeError, ValueError):
                    pass

                instance.is_order_moved = (
                    form.data.get(form.add_prefix("order_moved")) == "1"
                )
                if instance.is_order_moved:
                    has_moved_row = True

                # 행 이동은 기번 소속을 변경하지 않고 전체 표시 순서만 변경합니다.

                if idx < len(mh_adjusted_list):
                    raw_adjusted = (mh_adjusted_list[idx] or "").strip()
                    if raw_adjusted == "":
                        instance.adjusted_mh = None
                    else:
                        try:
                            instance.adjusted_mh = float(raw_adjusted)
                        except ValueError:
                            instance.adjusted_mh = None
                instance.session = session

                # 간비 항목은 개인 시간표 수동 입력을 유지해야 하므로
                # 통합 관리 저장 시 배정 로직에서 제외합니다.
                if instance.work_order == KANBI_WO:
                    instance.save()
                    continue

                worker_name_input = (
                    form.cleaned_data.get("assigned_text") or ""
                ).strip()
                if force_full_reassign:
                    worker_name_input = ""
                current_assigns = instance.assignments.filter(is_fixed=True)
                current_names_set = set(a.worker.name for a in current_assigns)

                raw_inputs = [
                    n.strip()
                    for n in re.split(r"[\n,]+", worker_name_input)
                    if n.strip()
                ]
                ordered_entries = []
                for item in raw_inputs:
                    if ":" in item:
                        name_part, mh_part = item.split(":", 1)
                        name = name_part.strip()
                        if name:
                            ordered_entries.append((name, None))
                    else:
                        for name in re.split(r"\s+", item):
                            if name.strip():
                                ordered_entries.append((name.strip(), None))

                if valid_names:
                    ordered_entries = [
                        (name, mh_val)
                        for name, mh_val in ordered_entries
                        if name in valid_names
                    ]

                ordered_names = []
                seen_names = set()
                name_to_mh = {}
                for name, mh_val in ordered_entries:
                    if name in seen_names:
                        if name_to_mh.get(name) is None and mh_val is not None:
                            name_to_mh[name] = mh_val
                        continue
                    ordered_names.append(name)
                    seen_names.add(name)
                    name_to_mh[name] = mh_val

                new_names_set = set(ordered_names)

                if new_names_set:
                    instance.is_manual = True
                else:
                    instance.is_manual = False

                instance.save()

                if new_names_set:
                    instance.assignments.all().delete()
                    # 조정값 우선 적용 (ID 기준)
                    adj_mh_val = None
                    if instance.pk and str(instance.pk) in adjusted_mh_map:
                        try:
                            adj_mh_val = float(adjusted_mh_map[str(instance.pk)])
                        except Exception:
                            adj_mh_val = None
                    elif mh_adjusted_list and idx < len(mh_adjusted_list):
                        try:
                            adj_mh_val = (
                                float(mh_adjusted_list[idx])
                                if mh_adjusted_list[idx].strip()
                                else None
                            )
                        except Exception:
                            adj_mh_val = None
                    total_mh = (
                        adj_mh_val
                        if adj_mh_val is not None
                        else float(instance.work_mh or 0.0)
                    )

                    workers_all = list(Worker.objects.filter(session=session))
                    name_to_worker = {w.name: w for w in workers_all}
                    selected_workers = [
                        name_to_worker[n] for n in ordered_names if n in name_to_worker
                    ]

                    if selected_workers:
                        unit = 0.1
                        total_rounded = round(total_mh, 1)

                        def _spread_by_tenth(total, count):
                            if count <= 0:
                                return []
                            base = math.floor((total / count) * 10) / 10
                            allocations = [round(base, 1)] * count
                            remain = round(total - sum(allocations), 1)
                            if remain < 0:
                                remain = 0.0
                            steps = int(round(remain / unit))
                            for i in range(steps):
                                idx = i % count
                                allocations[idx] = round(allocations[idx] + unit, 1)
                            return allocations

                        explicit_vals = [
                            name_to_mh.get(w.name) for w in selected_workers
                        ]
                        has_explicit = any(v is not None for v in explicit_vals)

                        if has_explicit:
                            allocations = []
                            provided_sum = 0.0
                            missing_indexes = []
                            for idx, val in enumerate(explicit_vals):
                                if val is None:
                                    allocations.append(None)
                                    missing_indexes.append(idx)
                                else:
                                    rounded_val = round(max(val, 0.0), 1)
                                    allocations.append(rounded_val)
                                    provided_sum += rounded_val

                            remaining = round(total_rounded - provided_sum, 1)
                            if remaining < 0:
                                remaining = 0.0

                            if missing_indexes:
                                spread = _spread_by_tenth(
                                    remaining, len(missing_indexes)
                                )
                                for idx, alloc in zip(missing_indexes, spread):
                                    allocations[idx] = alloc
                            elif remaining > 0:
                                steps = int(round(remaining / unit))
                                for i in range(steps):
                                    idx = i % len(allocations)
                                    allocations[idx] = round(allocations[idx] + unit, 1)

                        else:
                            allocations = _spread_by_tenth(
                                total_rounded, len(selected_workers)
                            )

                        for worker_obj, alloc in zip(selected_workers, allocations):
                            Assignment.objects.create(
                                work_item=instance,
                                worker=worker_obj,
                                is_fixed=True,
                                allocated_mh=alloc,
                            )
                else:
                    if current_names_set:
                        instance.assignments.all().delete()

            # 작업 행이 모두 다른 기번으로 이동해도 기존 기번 구역과
            # 우선순위는 유지합니다. 빈 기번 구역은 관리 화면에 계속
            # 표시되어 이후 작업을 다시 옮길 위치로 사용할 수 있습니다.

        if has_moved_row:
            session.items_use_global_order = True
        else:
            session.items_use_global_order = False
        session.save(update_fields=["items_use_global_order"])

        # ---------------------------------------------------------
        # 2. 자동 배정/스케줄 동기화 재실행
        # ---------------------------------------------------------
        strict_limit = True
        request.session[f"strict_limit_{session.id}"] = True
        run_auto_assign(
            session.id,
            adjusted_mh_map,
            allow_over_limit=not strict_limit,
        )
        unassigned_qs = (
            WorkItem.objects.filter(session=session, is_manual=False)
            .exclude(work_order__in=[KANBI_WO, DIRECT_WO])
            .annotate(assign_count=Count("assignments"))
            .filter(assign_count=0)
        )
        run_sync_schedule(session.id)

        if submit_intent == "delete_selected":
            return redirect("manhour:manage_items", session_id=session.id)

        return redirect("manhour:result_view", session_id=session.id)


# @method_decorator(csrf_exempt, name="dispatch")
class PasteDataView(MasterDataBaseMixin, View):
    def get(self, request):
        return render(request, "manhour/paste_data.html")

    def post(self, request):
        try:
            workplace = get_current_workplace(request)
            data = json.loads(request.body)

            if not isinstance(data, list):
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "리스트 형태(JSON 배열)로 보내야 합니다.",
                    },
                    status=400,
                )

            # ✅ 임시 OP 부여용 카운터: (gibun, wo)별로 9000부터
            temp_op_counter = {}

            normalized = []
            for item in data:
                gibun = (item.get("gibun_code") or "").strip().upper()
                wo = (item.get("work_order") or "").strip()
                op = (item.get("op") or "").strip()
                desc = (item.get("description") or "").strip()
                mh_raw = item.get("default_mh")

                # 완전 공란 행 스킵
                if not any([gibun, wo, op, desc, str(mh_raw or "").strip()]):
                    continue

                # 최소 3개 열이 입력된 경우만 저장
                filled_count = sum(
                    1
                    for v in [gibun, wo, op, desc, mh_raw]
                    if str(v or "").strip() != ""
                )
                if filled_count < 3:
                    continue

                # ✅ 기번은 필수
                if not gibun:
                    continue

                # ✅ 해결안 2: WO/OP 임시값 자동 부여
                if not wo:
                    wo = "UNKNOWN"

                if not op:
                    key = (gibun, wo)
                    n = temp_op_counter.get(key, 9000)
                    op = str(n)
                    temp_op_counter[key] = n + 1

                # MH 파싱
                try:
                    default_mh = float(mh_raw or 0)
                except (ValueError, TypeError):
                    default_mh = 0.0

                normalized.append(
                    {
                        "gibun_code": gibun,
                        "work_order": wo,
                        "op": op,
                        "description": desc,
                        "default_mh": default_mh,
                    }
                )

            # ✅ 정렬: gibun, wo, op(숫자 우선)
            def op_sort_key(op_str):
                s = str(op_str).strip()
                return (0, int(s)) if s.isdigit() else (1, s)

            normalized.sort(
                key=lambda x: (x["gibun_code"], x["work_order"], op_sort_key(x["op"]))
            )

            input_keys = {
                (item["gibun_code"], item["work_order"], item["op"])
                for item in normalized
            }
            existing_keys = set(
                TaskMaster.objects.filter(
                    site=workplace,
                    gibun_code__in={k[0] for k in input_keys},
                    work_order__in={k[1] for k in input_keys},
                    op__in={k[2] for k in input_keys},
                ).values_list("gibun_code", "work_order", "op")
            )
            duplicate_keys = sorted(input_keys & existing_keys)
            if duplicate_keys:
                preview = [
                    f"{gibun}/{wo}/{op}" for gibun, wo, op in duplicate_keys[:10]
                ]
                return JsonResponse(
                    {
                        "status": "error",
                        "message": (
                            "이미 등록된 데이터가 있습니다. 중복을 제거하고 다시 시도하세요."
                        ),
                        "duplicates": preview,
                    },
                    status=409,
                )

            saved_count = 0
            with transaction.atomic():
                for item in normalized:
                    TaskMaster.objects.update_or_create(
                        site=workplace,
                        gibun_code=item["gibun_code"],
                        work_order=item["work_order"],
                        op=item["op"],
                        defaults={
                            "description": item["description"],
                            "default_mh": item["default_mh"],
                        },
                    )
                    saved_count += 1

            return JsonResponse({"status": "success", "count": saved_count})

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "잘못된 JSON 형식입니다."}, status=400
            )
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)


class UpdateLimitsView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)

        for key, value in request.POST.items():
            if key.startswith("limit_"):
                worker_id = key.split("_")[1]
                new_limit = float(value)

                worker = get_object_or_404(Worker, id=worker_id, session=session)
                worker.limit_mh = new_limit
                worker.save()

        return redirect("manhour:result_view", session_id=session.id)


class DeleteSessionView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id, is_active=True)
        session.delete()
        return redirect("manhour:session_list")


class HistoryView(SimpleLoginRequiredMixin, ListView):
    model = WorkSession
    template_name = "manhour/history.html"
    context_object_name = "history_list"

    def get_queryset(self):
        workplace = get_current_workplace(self.request)
        cutoff = timezone.now() - timedelta(hours=get_history_visibility_hours())
        qs = (
            WorkSession.objects.filter(is_active=False, site=workplace)
            .filter(
                Q(finished_at__gte=cutoff)
                | Q(finished_at__isnull=True, created_at__gte=cutoff)
            )
            .order_by("-finished_at", "-created_at")
        )
        query = self.request.GET.get("q")
        if query:
            qs = qs.filter(
                Q(name__icontains=query)
                | Q(workitem__gibun_input__icontains=query)
                | Q(worker__name__icontains=query)
            ).distinct()
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["history_visibility_hours"] = get_history_visibility_hours()
        return context


@require_POST
def clear_history(request):
    if not request.session.get("is_authenticated"):
        return redirect("manhour:login")
    if not is_admin_request(request):
        messages.error(request, "관리자 권한이 필요합니다.")
        return redirect("manhour:history")
    workplace = get_current_workplace(request)
    WorkSession.objects.filter(is_active=False, site=workplace).delete()
    return redirect("manhour:history")


@require_POST
def delete_history_session(request, session_id):
    if not is_admin_request(request):
        messages.error(request, "관리자 권한이 필요합니다.")
        return redirect("manhour:history")

    session = get_session_or_404(request, session_id, is_active=False)
    session.delete()
    return redirect("manhour:history")


def _norm_int(v, default=None):
    try:
        return int(v)
    except Exception:
        return default


def _clip_if_invalid_time(s, e):
    if s is None or e is None:
        return None
    if e <= s:
        return None
    return (s, e)


class SaveManualInputView(SimpleLoginRequiredMixin, View):
    """
    ✅ 새 설계 포인트
    1) 요청으로 들어온 건 '간비(code)' 위주
    2) 저장 시점에 DB에 있는 기존 직비(wo/op)를 읽음
    3) 간비와 겹치는 기존 직비를 조각내서(앞/뒤) 다시 저장
    4) 간비는 우선순위로 저장
    """

    @transaction.atomic
    def post(self, request, session_id):
        try:
            data = json.loads(request.body or "{}")
            raw_assignments = data.get("assignments", [])
            apply_all = bool(data.get("apply_all"))

            session = get_session_any_status_or_404(request, session_id)

            # -----------------------------
            # 1) 들어온 간비 리스트 정리
            # -----------------------------
            kanbi_list = []
            if apply_all:
                worker_ids_all = list(session.worker_set.values_list("id", flat=True))
                row_templates = []
                seen_rows = set()

                for row in raw_assignments:
                    s = _norm_int(row.get("start_min"))
                    e = _norm_int(row.get("end_min"))
                    code = (row.get("code") or "").strip()

                    if s is None or e is None:
                        continue
                    if not code:
                        continue

                    if e <= s:
                        e += 1440

                    if _clip_if_invalid_time(s, e) is None:
                        continue

                    key = (code, s, e)
                    if key in seen_rows:
                        continue
                    seen_rows.add(key)
                    row_templates.append({"start_min": s, "end_min": e, "code": code})

                for worker_id in worker_ids_all:
                    for row in row_templates:
                        kanbi_list.append(
                            {
                                "worker_id": worker_id,
                                "start_min": row["start_min"],
                                "end_min": row["end_min"],
                                "code": row["code"],
                            }
                        )
            else:
                for row in raw_assignments:
                    worker_id = _norm_int(row.get("worker_id"))
                    s = _norm_int(row.get("start_min"))
                    e = _norm_int(row.get("end_min"))
                    code = (row.get("code") or "").strip()

                    if worker_id is None or s is None or e is None:
                        continue
                    if not code:
                        continue

                    # 야간 보정은 JS에서 했지만 혹시 몰라 서버에서도 보강
                    if e <= s:
                        e += 1440

                    # 시간 유효성
                    if _clip_if_invalid_time(s, e) is None:
                        continue

                    kanbi_list.append(
                        {
                            "worker_id": worker_id,
                            "start_min": s,
                            "end_min": e,
                            "code": code,
                        }
                    )

            if not kanbi_list:
                return JsonResponse(
                    {"status": "error", "message": "저장할 간비 데이터가 없습니다."},
                    status=400,
                )

            # -----------------------------
            # 2) 간비 저장 + 기존 스케줄 재계산
            # -----------------------------
            worker_ids = sorted(set(k["worker_id"] for k in kanbi_list))

            kanbi_item = get_or_create_common_item(session, KANBI_WO)

            # 기존 간비 제거(같은 작업자)
            Assignment.objects.filter(
                work_item=kanbi_item,
                worker_id__in=worker_ids,
            ).delete()

            # 간비 저장 (우선순위)
            new_kanbi_to_create = []
            for k in kanbi_list:
                new_kanbi_to_create.append(
                    Assignment(
                        work_item=kanbi_item,
                        worker_id=k["worker_id"],
                        code=k["code"],
                        start_min=k["start_min"],
                        end_min=k["end_min"],
                        allocated_mh=0.0,
                        is_fixed=True,
                    )
                )
            Assignment.objects.bulk_create(new_kanbi_to_create)

            # 기존 직비(일반 작업) 시간만 초기화 -> 재계산
            Assignment.objects.filter(
                work_item__session=session,
                worker_id__in=worker_ids,
            ).exclude(work_item__work_order__in=[KANBI_WO, DIRECT_WO]).update(
                start_min=None, end_min=None
            )

            run_sync_schedule(session.id)
            refresh_worker_totals(session)

            # -----------------------------
            # 6) 최종 정렬/후처리(선택)
            # -----------------------------
            # 시간표 화면에서 정렬이 start_min 기준이면 OK
            # 혹시 다른 기준이면 여기서 정렬 키를 보장해주는 후처리 메서드를 호출해도 됨.

            return JsonResponse(
                {
                    "status": "success",
                    "kanbi_saved": len(new_kanbi_to_create),
                }
            )

        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=400)


def _reset_manual_for_workers(session, worker_ids):
    kanbi_item = get_or_create_common_item(session, KANBI_WO)

    deleted_qs = Assignment.objects.filter(
        work_item=kanbi_item,
        worker_id__in=worker_ids,
    )
    deleted_count = deleted_qs.count()
    deleted_qs.delete()

    Assignment.objects.filter(
        work_item__session=session,
        worker_id__in=worker_ids,
    ).exclude(work_item__work_order__in=[KANBI_WO, DIRECT_WO]).update(
        start_min=None, end_min=None
    )

    run_sync_schedule(session.id)
    refresh_worker_totals(session)

    return deleted_count


class ResetManualInputView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_any_status_or_404(request, session_id)
        try:
            data = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            data = {}

        worker_id = data.get("worker_id")
        if worker_id in (None, "", "all"):
            worker_ids = list(session.worker_set.values_list("id", flat=True))
        else:
            try:
                worker_id = int(worker_id)
            except (TypeError, ValueError):
                return JsonResponse(
                    {"status": "error", "message": "잘못된 작업자 ID입니다."},
                    status=400,
                )
            if not session.worker_set.filter(id=worker_id).exists():
                return JsonResponse(
                    {"status": "error", "message": "작업자를 찾을 수 없습니다."},
                    status=404,
                )
            worker_ids = [worker_id]

        deleted_count = _reset_manual_for_workers(session, worker_ids)
        return JsonResponse({"status": "success", "deleted": deleted_count}, status=200)


class ResetWorkerManualInputView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id, worker_id):
        session = get_session_any_status_or_404(request, session_id)
        if not session.worker_set.filter(id=worker_id).exists():
            return JsonResponse(
                {"status": "error", "message": "작업자를 찾을 수 없습니다."},
                status=404,
            )

        deleted_count = _reset_manual_for_workers(session, [worker_id])
        return JsonResponse({"status": "success", "deleted": deleted_count}, status=200)


class PasteInputView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        session = get_session_or_404(request, session_id)
        workplace = get_current_workplace(request)
        taskmasters = TaskMaster.objects.filter(site=workplace).order_by("gibun_code")
        return render(
            request,
            "manhour/paste_data.html",
            {
                "session": session,
                "taskmasters": taskmasters,
            },
        )

    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)
        raw_data = request.POST.get("excel_data", "")
        workplace = get_current_workplace(request)

        if not raw_data:
            messages.warning(request, "입력된 데이터가 없어서 홈으로 돌아갑니다.")
            return redirect("manhour:index")

        new_items = []
        lines = raw_data.strip().split("\n")

        for idx, line in enumerate(lines):
            line = line.strip()
            if not line:
                continue

            if idx == 0 and (
                "기번" in line or "work order" in line.lower() or "wo" in line.lower()
            ):
                continue

            columns = line.split("\t")
            if len(columns) < 2:
                continue

            try:
                model_val = columns[0].strip()
                wo_val = columns[1].strip() if len(columns) > 1 else ""
                op_val = columns[2].strip() if len(columns) > 2 else ""
                desc_val = columns[3].strip() if len(columns) > 3 else ""
                mh_str = columns[4].strip() if len(columns) > 4 else ""

                if mh_str == "":
                    mh_val = 0.0
                else:
                    try:
                        mh_val = float(mh_str)
                    except ValueError:
                        continue

                if wo_val:
                    task_master, created = TaskMaster.objects.update_or_create(
                        site=workplace,
                        work_order=wo_val,
                        op=op_val,
                        defaults={
                            "gibun_code": model_val,
                            "description": desc_val,
                            "default_mh": mh_val,
                        },
                    )

                    new_items.append(
                        WorkItem(
                            session=session,
                            task_master=task_master,
                            model_type=model_val,
                            work_order=wo_val,
                            op=op_val,
                            description=desc_val,
                            work_mh=mh_val,
                        )
                    )
            except Exception:
                logger.exception("Failed to process pasted line: %s", line)
                continue

        if new_items:
            with transaction.atomic():
                WorkItem.objects.bulk_create(new_items)
        else:
            messages.warning(request, "저장할 유효한 데이터가 없습니다.")

        return redirect("manhour:index")


class PasteItemsView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)
        workplace = get_current_workplace(request)
        allow_duplicates = (
            request.headers.get("X-Allow-Duplicates", "").strip().lower() == "true"
        )

        try:
            data = json.loads(request.body or "[]")
            if not isinstance(data, list):
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "리스트 형태(JSON 배열)로 보내야 합니다.",
                    },
                    status=400,
                )

            normalized = []
            for item in data:
                gibun = (item.get("gibun_code") or "").strip().upper()
                wo = (item.get("work_order") or "").strip()
                op = (item.get("op") or "").strip()
                desc = (item.get("description") or "").strip()
                mh_raw = item.get("default_mh")

                if not any([gibun, wo, op, desc, str(mh_raw or "").strip()]):
                    continue
                if not gibun or not wo:
                    continue

                try:
                    mh_val = float(mh_raw or 0)
                except (ValueError, TypeError):
                    mh_val = 0.0

                normalized.append(
                    {
                        "gibun": gibun,
                        "wo": wo,
                        "op": op,
                        "desc": desc,
                        "mh": mh_val,
                    }
                )

            if not normalized:
                return JsonResponse(
                    {"status": "error", "message": "저장할 유효한 데이터가 없습니다."},
                    status=400,
                )

            # 현재 세션의 기번 + WO + OP가 같은 항목은 사용자 확인 후 등록 허용
            incoming_key_list = [
                (
                    item["gibun"].strip().upper(),
                    item["wo"].strip().upper(),
                    item["op"].strip().upper(),
                )
                for item in normalized
                if item.get("gibun") and item.get("wo") and item.get("op")
            ]
            incoming_keys = set(incoming_key_list)
            existing_keys = {
                (
                    (gibun or "").strip().upper(),
                    (wo or "").strip().upper(),
                    (op or "").strip().upper(),
                )
                for gibun, wo, op in WorkItem.objects.filter(session=session)
                .exclude(gibun_input__isnull=True)
                .exclude(gibun_input="")
                .exclude(work_order="")
                .exclude(op="")
                .values_list("gibun_input", "work_order", "op")
            }
            repeated_input_keys = {
                key for key in incoming_keys if incoming_key_list.count(key) > 1
            }
            duplicate_keys = sorted(
                (incoming_keys & existing_keys) | repeated_input_keys
            )
            if duplicate_keys and not allow_duplicates:
                preview = [
                    f"{gibun}/{wo}/{op}" for gibun, wo, op in duplicate_keys[:10]
                ]
                return JsonResponse(
                    {
                        "status": "duplicate_warning",
                        "message": (
                            "같은 기번, WO, OP가 있습니다. 그래도 등록하시겠습니까?"
                        ),
                        "duplicates": preview,
                    },
                    status=409,
                )

            existing_gibuns = set(
                GibunPriority.objects.filter(session=session).values_list(
                    "gibun", flat=True
                )
            )
            last_order = (
                GibunPriority.objects.filter(session=session).aggregate(Max("order"))[
                    "order__max"
                ]
                or 0
            )
            last_item_ordering = (
                WorkItem.objects.filter(session=session).aggregate(Max("ordering"))[
                    "ordering__max"
                ]
                or 0
            )

            new_priorities = []
            added_gibuns = set()
            work_items = []

            with transaction.atomic():
                for item in normalized:
                    last_item_ordering += 10
                    gibun = item["gibun"]

                    if gibun not in existing_gibuns and gibun not in added_gibuns:
                        last_order += 1
                        new_priorities.append(
                            GibunPriority(
                                session=session, gibun=gibun, order=last_order
                            )
                        )
                        added_gibuns.add(gibun)

                    task_master, _ = TaskMaster.objects.update_or_create(
                        site=workplace,
                        gibun_code=gibun,
                        work_order=item["wo"],
                        op=item["op"],
                        defaults={
                            "description": item["desc"],
                            "default_mh": item["mh"],
                        },
                    )

                    work_items.append(
                        WorkItem(
                            session=session,
                            task_master=task_master,
                            model_type=gibun,
                            gibun_input=gibun,
                            work_order=item["wo"],
                            op=item["op"],
                            description=item["desc"],
                            work_mh=item["mh"],
                            ordering=last_item_ordering,
                        )
                    )

                if new_priorities:
                    GibunPriority.objects.bulk_create(new_priorities)

                WorkItem.objects.bulk_create(work_items)

            return JsonResponse({"status": "success", "count": len(work_items)})

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "잘못된 JSON 형식입니다."}, status=400
            )
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)


class ExistingItemsView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        session = get_session_or_404(request, session_id)
        items = (
            WorkItem.objects.filter(session=session)
            .order_by("ordering", "id")
            .values(
                "id",
                "gibun_input",
                "work_order",
                "op",
                "description",
                "work_mh",
            )
        )
        payload = [
            {
                "id": item["id"],
                "gibun": item["gibun_input"],
                "work_order": item["work_order"],
                "op": item["op"],
                "description": item["description"],
                "work_mh": float(item["work_mh"] or 0.0),
            }
            for item in items
        ]
        return JsonResponse({"status": "success", "items": payload})


class DuplicateItemsView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)
        try:
            data = json.loads(request.body or "{}")
            item_ids = data.get("item_ids", [])
            if not isinstance(item_ids, list) or not item_ids:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "복제할 항목을 선택해주세요.",
                    },
                    status=400,
                )

            items = list(
                WorkItem.objects.filter(session=session, id__in=item_ids)
                .select_related("task_master")
                .order_by("ordering", "id")
            )
            if not items:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "복제할 항목을 찾을 수 없습니다.",
                    },
                    status=404,
                )

            last_ordering = (
                WorkItem.objects.filter(session=session).aggregate(Max("ordering"))[
                    "ordering__max"
                ]
                or 0
            )

            new_items = []
            for item in items:
                last_ordering += 10
                new_items.append(
                    WorkItem(
                        session=session,
                        task_master=item.task_master,
                        model_type=item.model_type,
                        gibun_input=item.gibun_input,
                        work_order=item.work_order,
                        op=item.op,
                        description=item.description,
                        work_mh=item.work_mh,
                        ordering=last_ordering,
                        is_manual=item.is_manual,
                    )
                )

            WorkItem.objects.bulk_create(new_items)
            return JsonResponse({"status": "success", "count": len(new_items)})

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "잘못된 JSON 형식입니다."},
                status=400,
            )
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)


class MasterItemsView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        workplace = get_current_workplace(request)
        items = (
            TaskMaster.objects.filter(site=workplace)
            .order_by("gibun_code", "work_order", "op")
            .values(
                "id",
                "gibun_code",
                "work_order",
                "op",
                "description",
                "default_mh",
            )
        )
        payload = [
            {
                "id": item["id"],
                "gibun": item["gibun_code"],
                "work_order": item["work_order"],
                "op": item["op"],
                "description": item["description"],
                "work_mh": float(item["default_mh"] or 0.0),
            }
            for item in items
        ]
        return JsonResponse({"status": "success", "items": payload})


class DuplicateMasterItemsView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)
        try:
            data = json.loads(request.body or "{}")
            item_ids = data.get("item_ids", [])
            if not isinstance(item_ids, list) or not item_ids:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "추가할 항목을 선택해주세요.",
                    },
                    status=400,
                )

            masters = list(
                TaskMaster.objects.filter(id__in=item_ids).order_by(
                    "gibun_code", "work_order", "op"
                )
            )
            if not masters:
                return JsonResponse(
                    {
                        "status": "error",
                        "message": "추가할 항목을 찾을 수 없습니다.",
                    },
                    status=404,
                )

            existing_gibuns = set(
                GibunPriority.objects.filter(session=session).values_list(
                    "gibun", flat=True
                )
            )
            last_order = (
                GibunPriority.objects.filter(session=session).aggregate(Max("order"))[
                    "order__max"
                ]
                or 0
            )
            last_item_ordering = (
                WorkItem.objects.filter(session=session).aggregate(Max("ordering"))[
                    "ordering__max"
                ]
                or 0
            )

            new_priorities = []
            added_gibuns = set()
            new_items = []

            for master in masters:
                last_item_ordering += 10
                gibun = (master.gibun_code or "").strip().upper()

                if gibun and gibun not in existing_gibuns and gibun not in added_gibuns:
                    last_order += 1
                    new_priorities.append(
                        GibunPriority(session=session, gibun=gibun, order=last_order)
                    )
                    added_gibuns.add(gibun)

                new_items.append(
                    WorkItem(
                        session=session,
                        task_master=master,
                        model_type=gibun,
                        gibun_input=gibun,
                        work_order=master.work_order,
                        op=master.op,
                        description=master.description,
                        work_mh=master.default_mh or 0.0,
                        ordering=last_item_ordering,
                    )
                )

            with transaction.atomic():
                if new_priorities:
                    GibunPriority.objects.bulk_create(new_priorities)
                WorkItem.objects.bulk_create(new_items)

            return JsonResponse({"status": "success", "count": len(new_items)})

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "잘못된 JSON 형식입니다."},
                status=400,
            )
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)


class AssignedSummaryView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        workplace = get_current_workplace(request)
        session = get_object_or_404(
            WorkSession,
            id=session_id,
            site=workplace,
        )

        common_schedule = []

        workers = session.worker_set.all().order_by("name")
        workers_schedule = []

        for w in workers:
            assigns = Assignment.objects.filter(
                work_item__session=session, worker=w
            ).select_related("work_item")

            total_mh = 0.0
            direct_mh = 0.0
            kanbi_mh = 0.0
            task_count = 0

            fixed_list = []
            occupied_slots = []
            floating_list = []

            for a in assigns:
                wi = a.work_item
                wo_raw = (wi.work_order or "").strip()
                op_raw = wi.op
                gibun_raw = wi.gibun_input
                desc_raw = wi.description

                if wo_raw in (KANBI_WO, DIRECT_WO):
                    desc_disp = a.code if a.code else ""
                else:
                    desc_disp = desc_raw

                if wo_raw in (KANBI_WO, DIRECT_WO):
                    if a.start_min is not None and a.end_min is not None:
                        dur = a.end_min - a.start_min
                        if dur > 0:
                            mh_val = dur / 60.0
                            if wo_raw == KANBI_WO:
                                code_val = (a.code or "").strip()
                                if code_val not in ("", "0"):
                                    total_mh += mh_val
                                    kanbi_mh += mh_val
                            else:
                                total_mh += mh_val
                                direct_mh += mh_val
                else:
                    mh_val = float(a.allocated_mh or 0.0)
                    total_mh += mh_val
                    direct_mh += mh_val

                is_fixed = (
                    a.start_min is not None
                    and a.end_min is not None
                    and (wo_raw in (KANBI_WO, DIRECT_WO))
                )

                if is_fixed:
                    fixed_list.append(
                        {
                            "wo": wo_raw,
                            "op": op_raw,
                            "gibun": gibun_raw,
                            "desc": desc_disp,
                            "mh": float(a.allocated_mh or 0.0),
                            "start_str": format_min_to_time(a.start_min),
                            "end_str": format_min_to_time(a.end_min),
                            "start_min": a.start_min,
                            "is_fixed": True,
                            "class": (
                                "table-warning"
                                if wo_raw == KANBI_WO
                                else (
                                    "table-secondary"
                                    if wo_raw == DIRECT_WO
                                    else "table-info"
                                )
                            ),
                        }
                    )
                    occupied_slots.append({"start": a.start_min, "end": a.end_min})

                    if wo_raw not in (KANBI_WO, DIRECT_WO):
                        task_count += 1
                else:
                    floating_list.append(
                        {
                            "wo": wo_raw,
                            "op": op_raw,
                            "gibun": gibun_raw,
                            "desc": desc_disp,
                            "mh": float(a.allocated_mh or 0.0),
                            "sort_key": (
                                gibun_raw or "z",
                                wo_raw or "z",
                                op_raw or "z",
                            ),
                        }
                    )

                    if wo_raw not in (KANBI_WO, DIRECT_WO):
                        task_count += 1

            floating_list.sort(key=lambda x: x["sort_key"])

            try:
                calc = ScheduleCalculator(
                    floating_list,
                    fixed_slots=occupied_slots,
                    shift_type=session.shift_type,
                )
                calculated_schedule = calc.calculate()
            except Exception:
                logger.exception("Failed to calculate assigned summary schedule")
                for item in floating_list:
                    item["start_str"] = "-"
                    item["end_str"] = "-"
                calculated_schedule = floating_list

            final_schedule = fixed_list + calculated_schedule
            final_schedule.sort(
                key=lambda x: get_adjusted_min(x.get("start_min"), session.shift_type)
            )

            total_limit = 12.0
            direct_limit = float(w.limit_mh or 0.0)
            direct_ratio = min(
                (direct_mh / total_limit) * 100 if total_limit else 0, 100
            )
            remaining_ratio = max(0.0, 100 - direct_ratio)
            kanbi_ratio = min(
                (kanbi_mh / total_limit) * 100 if total_limit else 0,
                remaining_ratio,
            )
            is_overload = direct_limit > 0 and direct_mh > direct_limit

            workers_schedule.append(
                {
                    "worker": w,
                    "worker_name": w.name,
                    "is_night": session.shift_type == "NIGHT",
                    "total_limit": round(total_limit, 1),
                    "direct_limit": round(direct_limit, 1),
                    "total_mh": round(total_mh, 1),
                    "direct_mh": round(direct_mh, 1),
                    "kanbi_mh": round(kanbi_mh, 1),
                    "direct_ratio": round(direct_ratio, 1),
                    "kanbi_ratio": round(kanbi_ratio, 1),
                    "total_ratio": round(
                        (total_mh / total_limit) * 100 if total_limit else 0, 1
                    ),
                    "is_overload": is_overload,
                    "task_count": task_count,
                    "schedule": final_schedule,
                }
            )

        return render(
            request,
            "manhour/assigned_summary.html",
            {
                "session": session,
                "workers_schedule": workers_schedule,
                "common_schedule": common_schedule,
            },
        )


class PersonalScheduleView(
    WorkplaceScopedQuerysetMixin, SimpleLoginRequiredMixin, DetailView
):
    model = WorkSession
    template_name = "manhour/personal_schedule.html"
    context_object_name = "session"
    pk_url_kwarg = "session_id"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        worker_id = self.request.GET.get("worker_id")

        gibun_priorities = GibunPriority.objects.filter(session=self.object)
        prio_map = {gp.gibun: gp.order for gp in gibun_priorities}

        if not worker_id:
            return context

        session = self.object
        worker = get_object_or_404(Worker, id=worker_id, session=session)

        assignments = (
            Assignment.objects.filter(work_item__session=session, worker=worker)
            .select_related("work_item", "worker")
            .order_by("id")
        )

        fixed_schedule = []
        occupied_slots = []
        floating_tasks = []

        manual_edit_list = []
        total_mh = 0.0
        task_count = 0
        unique_wo_set = set()

        for a in assignments:
            wi = a.work_item
            wo_raw = (wi.work_order or "").strip()
            op_raw = wi.op
            gibun_val = wi.gibun_input or ""
            ordering_val = wi.ordering
            item_id = wi.id
            prio_rank = prio_map.get(gibun_val, 1)
            if wo_raw in (KANBI_WO, DIRECT_WO):
                desc_disp = a.code if a.code else ""
            else:
                desc_disp = wi.description

            if wo_raw in (KANBI_WO, DIRECT_WO):
                if a.start_min is not None and a.end_min is not None:
                    dur = a.end_min - a.start_min
                    if dur > 0:
                        mh_val = dur / 60.0
                        if wo_raw == KANBI_WO:
                            code_val = (a.code or "").strip()
                            if code_val not in ("", "0"):
                                total_mh += mh_val
                        else:
                            total_mh += mh_val
            else:
                total_mh += float(a.allocated_mh or 0.0)

            item_data = {
                "wo": wo_raw,
                "op": op_raw,
                "desc": desc_disp,
                "mh": float(a.allocated_mh or 0.0),
                "gibun": gibun_val,
                "sort_key": (
                    (ordering_val, item_id)
                    if session.items_use_global_order
                    else (prio_rank, gibun_val, ordering_val, item_id)
                ),
            }

            is_fixed_anchor = False
            if a.start_min is not None and a.end_min is not None:
                if wo_raw in (KANBI_WO, DIRECT_WO):
                    is_fixed_anchor = True

                    if wo_raw == KANBI_WO:
                        s_hhmm = format_min_to_time(a.start_min).replace(":", "")
                        e_hhmm = format_min_to_time(a.end_min).replace(":", "")
                        manual_edit_list.append(
                            {
                                "id": wi.id,
                                "code": desc_disp,
                                "start": s_hhmm,
                                "end": e_hhmm,
                            }
                        )

            if is_fixed_anchor:
                item_data.update(
                    {
                        "start_min": a.start_min,
                        "end_min": a.end_min,
                        "is_fixed": True,
                        "start_str": format_min_to_time(a.start_min),
                        "end_str": format_min_to_time(a.end_min),
                    }
                )
                fixed_schedule.append(item_data)
                occupied_slots.append({"start": a.start_min, "end": a.end_min})

                if wo_raw not in (KANBI_WO, DIRECT_WO):
                    task_count += 1
                    if wo_raw:
                        unique_wo_set.add(wo_raw)
            else:
                item_data["start_min"] = None
                item_data["end_min"] = None
                floating_tasks.append(item_data)

                if wo_raw not in (KANBI_WO, DIRECT_WO):
                    task_count += 1
                    if wo_raw:
                        unique_wo_set.add(wo_raw)

        floating_tasks.sort(key=lambda x: x.get("sort_key"))

        calculated_schedule = []
        if floating_tasks:
            try:
                calc = ScheduleCalculator(
                    floating_tasks,
                    fixed_slots=occupied_slots,
                    shift_type=session.shift_type,
                )
                calculated_schedule = calc.calculate()
            except Exception:
                logger.exception("Failed to calculate personal schedule")
                calculated_schedule = floating_tasks

        raw_combined = fixed_schedule + calculated_schedule
        raw_combined.sort(
            key=lambda x: get_adjusted_min(x.get("start_min"), session.shift_type)
        )

        final_schedule = []
        last_end_min = 0

        night_start_offset = 21 * 60 if session.shift_type == "NIGHT" else 0
        if session.shift_type == "NIGHT":
            last_end_min = 20 * 60

        def _format_start_min(value):
            return "00:00" if value == 1440 else format_min_to_time(value)

        for item in raw_combined:
            s = item.get("start_min")
            e = item.get("end_min")

            if s is None or e is None:
                item["start_str"] = "-"
                item["end_str"] = "-"
                final_schedule.append(item)
                continue

            if s > last_end_min:
                final_schedule.append(
                    {
                        "wo": "EMPTY_SLOT",
                        "start_min": last_end_min,
                        "end_min": s,
                        "start_str": _format_start_min(last_end_min),
                        "end_str": format_min_to_time(s),
                    }
                )

            if s < 1440 and e > 1440:
                part1 = item.copy()
                part1.update(
                    {
                        "end_min": 1440,
                        "start_str": format_min_to_time(s),
                        "end_str": "24:00",
                    }
                )
                final_schedule.append(part1)

                part2 = item.copy()
                part2.update(
                    {
                        "start_min": 1440,
                        "start_str": "00:00",
                        "end_str": format_min_to_time(e),
                    }
                )
                final_schedule.append(part2)
            else:
                item["start_str"] = _format_start_min(s)
                item["end_str"] = format_min_to_time(e)
                final_schedule.append(item)

            last_end_min = e

        # 입력 순서를 유지하기 위해 정렬하지 않습니다.

        context.update(
            {
                "worker": worker,
                "schedule": final_schedule,
                "worker_name": worker.name,
                "worker_id": int(worker_id),
                "total_mh": round(total_mh, 1),
                "task_count": task_count,
                "unique_wo_count": len(unique_wo_set),
                "manual_data_json": json.dumps(manual_edit_list),
            }
        )

        return context


class DeleteTaskMasterView(SimpleLoginRequiredMixin, View):
    def get(self, request, pk=None, session_id=None, **kwargs):
        return redirect("manhour:master_data_list")

    def post(self, request, pk=None, session_id=None, **kwargs):
        target_pk = pk or session_id
        try:
            workplace = get_current_workplace(request)
            task = get_object_or_404(TaskMaster, pk=target_pk, site=workplace)
            task.delete()
        except Exception as e:
            messages.error(request, f"삭제 중 오류가 발생했습니다: {e}")

        next_url = request.POST.get("next") or "manhour:master_data_list"
        return redirect(next_url)


class LegacyUploadRedirectView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id, *args, **kwargs):
        return redirect("manhour:manage_items", session_id=session_id)

    def post(self, request, session_id, *args, **kwargs):
        return redirect("manhour:manage_items", session_id=session_id)


class AddSingleItemView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id):
        return redirect("manhour:manage_items", session_id=session_id)

    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)

        gibun = request.POST.get("gibun", "").strip()
        wo = request.POST.get("wo", "").strip()
        op = request.POST.get("op", "").strip()
        desc = request.POST.get("description", "").strip()
        mh_str = request.POST.get("mh", "0")
        worker_name = request.POST.get("worker_name", "").strip()

        try:
            mh = float(mh_str)
        except ValueError:
            mh = 0.0

        if gibun and wo:
            # 1. 일감 생성
            item = WorkItem.objects.create(
                session=session,
                gibun_input=gibun,
                work_order=wo,
                op=op,
                description=desc,
                work_mh=mh,
            )

            # 2. 기번 우선순위 보장
            if not GibunPriority.objects.filter(session=session, gibun=gibun).exists():
                last_prio = GibunPriority.objects.filter(session=session).aggregate(
                    Max("order")
                )["order__max"]
                new_order = (last_prio or 0) + 1
                GibunPriority.objects.create(
                    session=session, gibun=gibun, order=new_order
                )

            # 3. 작업자 배정 (선택)
            if worker_name:
                worker, created = Worker.objects.get_or_create(
                    session=session,
                    name=worker_name,
                )
                if created:
                    worker.limit_mh = get_default_worker_limit_mh(session.site)
                    worker.save(update_fields=["limit_mh"])

                # [수정] create -> update_or_create (IntegrityError 방지)
                Assignment.objects.update_or_create(
                    work_item=item,
                    worker=worker,
                    start_min__isnull=True,
                    end_min__isnull=True,
                    defaults={"allocated_mh": mh, "is_fixed": False},
                )
                item.is_manual = True
            else:
                item.is_manual = False

            item.save(update_fields=["is_manual"])

            # 4. 자동 배정 및 갱신
            adjusted_mh_map = request.session.get(f"adjusted_mh_map_{session.id}", {})
            run_auto_assign(session.id, adjusted_mh_map)
        else:
            messages.error(request, "기번과 Work Order는 필수 입력값입니다.")

        return redirect("manhour:manage_items", session_id=session_id)


class FinishSessionView(SimpleAdminRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)
        session.is_active = False
        session.finished_at = timezone.now()
        session.save(update_fields=["is_active", "finished_at"])
        return redirect("manhour:history")


class ResetAllSessionsView(SimpleAdminRequiredMixin, View):
    def post(self, request):
        workplace = get_current_workplace(request)
        qs = WorkSession.objects.filter(is_active=True, site=workplace)
        session_count = qs.count()
        if session_count > 0:
            qs.delete()
        return redirect("manhour:index")


class CheckGibunView(View):
    def get(self, request):
        gibun = request.GET.get("gibun", "").strip().upper()

        if not gibun:
            return JsonResponse({"exists": False})

        workplace = get_current_workplace(request)
        exists = TaskMaster.objects.filter(gibun_code=gibun, site=workplace).exists()

        return JsonResponse({"exists": exists})


class MasterDataListView(SimpleLoginRequiredMixin, ListView):
    model = TaskMaster
    template_name = "manhour/master_data_list.html"
    context_object_name = "taskmasters"

    def get_queryset(self):
        purge_expired_taskmasters()
        workplace = get_current_workplace(self.request)
        return TaskMaster.objects.filter(site=workplace).order_by(
            "gibun_code", "work_order", "op"
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["total_count"] = self.object_list.count()
        source = self.request.GET.get("from")
        if source == "index":
            back_url = reverse("manhour:index")
        elif source == "paste_data":
            back_url = reverse("manhour:paste_data")
        else:
            back_url = reverse("manhour:paste_data")
        context["back_url"] = back_url
        return context


class MasterDataBulkEditView(SimpleLoginRequiredMixin, View):
    template_name = "manhour/master_data_edit.html"

    def get_queryset(self, request):
        workplace = get_current_workplace(request)
        return TaskMaster.objects.filter(site=workplace).order_by(
            "gibun_code", "work_order", "op"
        )

    def get(self, request):
        TaskMasterFormSet = modelformset_factory(
            TaskMaster, form=TaskMasterForm, extra=0
        )
        queryset = self.get_queryset(request)
        formset = TaskMasterFormSet(queryset=queryset)
        context = {
            "formset": formset,
            "total_count": queryset.count(),
        }
        return render(request, self.template_name, context)

    def post(self, request):
        TaskMasterFormSet = modelformset_factory(
            TaskMaster, form=TaskMasterForm, extra=0
        )
        queryset = self.get_queryset(request)
        formset = TaskMasterFormSet(request.POST, queryset=queryset)

        action = request.POST.get("action")
        selected_ids = request.POST.getlist("selected_ids")
        selected_ids = {int(item_id) for item_id in selected_ids if item_id.isdigit()}

        if action == "delete_selected":
            if not selected_ids:
                messages.info(request, "삭제할 항목을 선택해주세요.")
                return redirect("manhour:master_data_edit")

            workplace = get_current_workplace(request)
            deleted_count, _ = TaskMaster.objects.filter(
                site=workplace, id__in=selected_ids
            ).delete()
            if deleted_count == 0:
                messages.info(request, "삭제할 데이터가 없습니다.")
            return redirect("manhour:master_data_edit")

        if not formset.is_valid():
            context = {
                "formset": formset,
                "total_count": queryset.count(),
            }
            return render(request, self.template_name, context)

        if not selected_ids:
            formset.save()
            return redirect("manhour:master_data_list")

        for form in formset.forms:
            if form.instance and form.instance.pk in selected_ids:
                form.save()

        return redirect("manhour:master_data_list")

        context = {
            "formset": formset,
            "total_count": queryset.count(),
        }
        return render(request, self.template_name, context)


class MasterDataCountApiView(MasterDataBaseMixin, View):
    def get(self, request):
        count = self.get_master_data_count()
        return JsonResponse({"count": count})


class DashboardCountsApiView(MasterDataBaseMixin, View):
    def get(self, request, *args, **kwargs):
        workplace = get_current_workplace(request)
        active_count = WorkSession.objects.filter(
            is_active=True,
            site=workplace,
        ).count()

        history_cutoff = timezone.now() - timedelta(
            hours=get_history_visibility_hours()
        )
        history_count = (
            WorkSession.objects.filter(is_active=False, site=workplace)
            .filter(
                Q(finished_at__gte=history_cutoff)
                | Q(finished_at__isnull=True, created_at__gte=history_cutoff)
            )
            .count()
        )

        master_data_count = self.get_master_data_count()

        return JsonResponse(
            {
                "active_count": active_count,
                "history_count": history_count,
                "master_data_count": master_data_count,
            }
        )


def _fetch_checkwx_metar():
    api_key = getattr(settings, "CHECKWX_API_KEY", "")
    if not api_key:
        return []

    stations = getattr(settings, "CHECKWX_STATIONS", "RKSI,RKSS")
    stations = ",".join(
        [code.strip().upper() for code in stations.split(",") if code.strip()]
    )
    if not stations:
        return []

    url = f"https://api.checkwx.com/metar/{stations}/decoded"

    try:
        response = requests.get(
            url,
            headers={"X-API-Key": api_key},
            timeout=6,
        )
        if not response.ok:
            return []
        payload = response.json()
    except (requests.RequestException, ValueError):
        return []

    data = payload.get("data", []) if payload else []
    results = []
    for item in data:
        wind_data = item.get("wind") or {}
        wind_dir = wind_data.get("degrees")
        wind_speed = wind_data.get("speed_kts")
        pressure_hpa = item.get("barometer", {}).get("hpa") or item.get(
            "altimeter", {}
        ).get("hpa")

        raw_text = item.get("raw_text") or ""
        condition = "-"
        if "CAVOK" in raw_text.upper():
            condition = "CAVOK"
        else:
            clouds = item.get("clouds") or []
            ceiling = next(
                (
                    cloud
                    for cloud in clouds
                    if (cloud.get("code") or "").upper() in {"BKN", "OVC", "VV"}
                ),
                clouds[0] if clouds else None,
            )
            if ceiling:
                cloud_code = (ceiling.get("code") or "").upper()
                cloud_base = ceiling.get("base_feet_agl")
                if cloud_code and cloud_base is not None:
                    condition = f"{cloud_code} {cloud_base}ft"
                elif cloud_code:
                    condition = cloud_code

        results.append(
            {
                "icao": item.get("icao"),
                "station": item.get("station", {}).get("name"),
                "observed": item.get("observed"),
                "raw_text": raw_text,
                "flight_category": item.get("flight_category"),
                "temp_c": item.get("temperature", {}).get("celsius"),
                "dewpoint_c": item.get("dewpoint", {}).get("celsius"),
                "humidity": item.get("humidity"),
                "condition": condition,
                "wind": wind_dir and wind_speed and f"{wind_dir}° {wind_speed}kt",
                "wind_dir": wind_dir,
                "wind_speed": wind_speed,
                "pressure_hpa": pressure_hpa,
                "visibility": item.get("visibility", {}).get("meters"),
            }
        )
    return results


class CheckWxMetarApiView(View):
    def get(self, request, *args, **kwargs):
        cached = cache.get(CHECKWX_CACHE_KEY)
        # 일시적인 외부 통신 실패로 저장된 빈 목록은 사용하지 않습니다.
        if cached:
            return JsonResponse({"stations": cached})

        stations = _fetch_checkwx_metar()
        if stations:
            cache_seconds = getattr(settings, "CHECKWX_CACHE_SECONDS", 600)
            cache.set(CHECKWX_CACHE_KEY, stations, cache_seconds)
        else:
            cache.delete(CHECKWX_CACHE_KEY)
        return JsonResponse({"stations": stations})


class TaskMasterDeleteView(
    WorkplaceScopedQuerysetMixin, SimpleLoginRequiredMixin, DeleteView
):
    model = TaskMaster
    success_url = reverse_lazy("manhour:paste_data")  # 기본값

    def form_valid(self, form):
        self.object = self.get_object()
        self.object.delete()
        # 돌아갈 페이지 유동적 처리
        next_page = self.request.POST.get("next")
        if next_page == "manhour:master_data_list":
            return redirect("manhour:master_data_list")
        if next_page == "manhour:master_data_edit":
            return redirect("manhour:master_data_edit")
        return redirect(self.success_url)


class TaskMasterDeleteAllView(SimpleAdminRequiredMixin, View):
    def post(self, request):
        workplace = get_current_workplace(request)
        count = TaskMaster.objects.filter(site=workplace).count()
        if count > 0:
            TaskMaster.objects.filter(site=workplace).delete()
        else:
            messages.info(request, "삭제할 데이터가 없습니다.")

        next_page = request.POST.get("next")
        if next_page == "manhour:master_data_list":
            return redirect("manhour:master_data_list")
        if next_page == "manhour:master_data_edit":
            return redirect("manhour:master_data_edit")
        return redirect("manhour:paste_data")


class ReorderItemsView(SimpleLoginRequiredMixin, View):
    def post(self, request, session_id):
        session = get_session_or_404(request, session_id)

        try:
            data = json.loads(request.body or "{}")
            ordered_ids = data.get("ordered_ids") or []

            if not isinstance(ordered_ids, list):
                return JsonResponse(
                    {"status": "error", "message": "잘못된 요청입니다."},
                    status=400,
                )

            try:
                ordered_ids_int = [int(x) for x in ordered_ids]
            except (TypeError, ValueError):
                return JsonResponse(
                    {"status": "error", "message": "ID 형식이 올바르지 않습니다."},
                    status=400,
                )

            items = list(
                WorkItem.objects.filter(session=session, id__in=ordered_ids_int)
            )
            if len(items) != len(ordered_ids_int):
                return JsonResponse(
                    {"status": "error", "message": "항목을 찾을 수 없습니다."},
                    status=400,
                )

            item_map = {item.id: item for item in items}

            with transaction.atomic():
                for idx, item_id in enumerate(ordered_ids_int, start=1):
                    item = item_map.get(item_id)
                    if not item:
                        continue
                    new_ordering = idx * 10
                    if item.ordering != new_ordering:
                        item.ordering = new_ordering
                        item.save(update_fields=["ordering"])
                session.items_use_global_order = True
                session.save(update_fields=["items_use_global_order"])

            return JsonResponse({"status": "success"})

        except json.JSONDecodeError:
            return JsonResponse(
                {"status": "error", "message": "잘못된 JSON 형식입니다."},
                status=400,
            )
        except Exception as e:
            return JsonResponse({"status": "error", "message": str(e)}, status=500)


class ReorderGibunView(SimpleLoginRequiredMixin, View):
    def get(self, request, session_id, gibun_name, direction):
        return self._reorder(request, session_id, gibun_name, direction)

    def post(self, request, session_id, gibun_name, direction):
        return self._reorder(request, session_id, gibun_name, direction, ajax=True)

    def _reorder(self, request, session_id, gibun_name, direction, ajax=False):
        session = get_session_or_404(request, session_id)

        # 1. 현재 세션의 모든 기번 우선순위 객체를 순서대로 가져옴
        priorities = list(
            GibunPriority.objects.filter(session=session).order_by("order")
        )

        # 2. 이동할 대상 객체 찾기
        # (URL에서 한글이 넘어올 수 있으므로 정확히 매칭)
        target_gp = next((gp for gp in priorities if gp.gibun == gibun_name), None)

        if not target_gp:
            if ajax:
                return JsonResponse(
                    {"status": "error", "message": "기번을 찾을 수 없습니다."},
                    status=404,
                )
            return redirect("manhour:manage_items", session_id=session.id)

        # 3. 리스트 내 인덱스 찾기
        try:
            current_idx = priorities.index(target_gp)
        except ValueError:
            if ajax:
                return JsonResponse(
                    {"status": "error", "message": "기번을 찾을 수 없습니다."},
                    status=404,
                )
            return redirect("manhour:manage_items", session_id=session.id)

        # 4. 순서 바꾸기 (Swap)
        if direction == "up" and current_idx > 0:
            priorities[current_idx], priorities[current_idx - 1] = (
                priorities[current_idx - 1],
                priorities[current_idx],
            )

        elif direction == "down" and current_idx < len(priorities) - 1:
            priorities[current_idx], priorities[current_idx + 1] = (
                priorities[current_idx + 1],
                priorities[current_idx],
            )
        else:
            if ajax:
                return JsonResponse(
                    {
                        "status": "success",
                        "moved": False,
                        "message": "더 이상 이동할 수 없습니다.",
                    }
                )

        # 5. 재번호 매기기 (1, 2, 3... 순서로 DB 업데이트)
        with transaction.atomic():
            for i, gp in enumerate(priorities):
                new_order = i + 1
                if gp.order != new_order:
                    gp.order = new_order
                    gp.save(update_fields=["order"])

            ordered_items = []
            seen_gibuns = set()
            items = list(
                WorkItem.objects.filter(session=session).order_by("ordering", "id")
            )

            for gp in priorities:
                gibun_key = (gp.gibun or "").strip().upper()
                if not gibun_key or gibun_key in seen_gibuns:
                    continue
                seen_gibuns.add(gibun_key)
                ordered_items.extend(
                    item
                    for item in items
                    if (
                        item.gibun_input or ""
                    ).strip().upper()
                    == gibun_key
                )

            ordered_items.extend(
                item
                for item in items
                if (
                    item.gibun_input or ""
                ).strip().upper()
                not in seen_gibuns
            )

            for position, item in enumerate(ordered_items, start=1):
                item.ordering = position * 10
            WorkItem.objects.bulk_update(ordered_items, ["ordering"])

            session.items_use_global_order = False
            session.save(update_fields=["items_use_global_order"])

            adjusted_mh_map = request.session.get(
                f"adjusted_mh_map_{session.id}",
                {},
            )
            request.session[f"strict_limit_{session.id}"] = True
            run_auto_assign(
                session.id,
                adjusted_mh_map,
                allow_over_limit=False,
            )
            run_sync_schedule(session.id)
            refresh_worker_totals(session)

        # 6. 관리 페이지로 복귀
        if ajax:
            return JsonResponse(
                {
                    "status": "success",
                    "moved": True,
                    "gibun": gibun_name,
                    "direction": direction,
                }
            )
        return redirect("manhour:manage_items", session_id=session.id)
