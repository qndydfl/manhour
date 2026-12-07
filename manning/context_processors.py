from django.conf import settings

from .models import WorkSession
from manhour.models import Workplace


def active_session_status(request):
    active_count = WorkSession.objects.filter(is_active=True).count()
    context = {
        "active_count": active_count,
        "site_revision": settings.SITE_REVISION,
        "site_last_updated": settings.SITE_LAST_UPDATED,
    }
    code = request.session.get("workplace")
    if code:
        context["current_team_name"] = (
            Workplace.objects.filter(code=code).values_list("team__name", flat=True).first()
            or ""
        )
    if request.session.get("user_role") == "admin":
        groups_by_team = {}
        for group in Workplace.objects.filter(is_active=True).select_related("team"):
            team_name = group.team.name if group.team_id else "팀 미지정"
            groups_by_team.setdefault(team_name, []).append(group)
        context["portal_workplace_groups"] = sorted(
            groups_by_team.items(), key=lambda item: (item[0] == "팀 미지정", item[0])
        )
    return context
