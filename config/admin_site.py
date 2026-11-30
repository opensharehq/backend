"""
Custom Django Admin site backed by GitHub OAuth login.

Anonymous visitors see a form that starts GitHub OAuth. Authenticated non-staff
users see a dedicated no-permission page.
"""

from django.contrib.admin.sites import AdminSite
from django.http import HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers


class GitHubAdminSite(AdminSite):
    """Admin site that delegates authentication to GitHub OAuth."""

    site_header = "OpenShare 管理后台"
    site_title = "OpenShare 管理后台"
    index_title = "欢迎使用 OpenShare 管理后台"

    def login(self, request, extra_context=None):
        """
        Replace the username/password form with a GitHub OAuth form.

        - Already-authenticated staff users are sent to the admin index.
        - Authenticated non-staff users see ``admin/no_permission.html``.
        - Anonymous users can submit a form to start GitHub OAuth with the
          original ``next`` URL preserved.
        """
        if request.user.is_authenticated:
            if self.has_permission(request):
                index_path = reverse(f"{self.name}:index", current_app=self.name)
                return HttpResponseRedirect(index_path)
            context = {
                "site_header": self.site_header,
                "site_title": self.site_title,
                "user": request.user,
            }
            return render(request, "admin/no_permission.html", context, status=403)

        next_url = (
            request.GET.get("next")
            or request.POST.get("next")
            or reverse(f"{self.name}:index", current_app=self.name)
        )
        response = render(
            request,
            "admin/social_login.html",
            {
                **self.each_context(request),
                "title": "登录",
                "action": reverse("social:begin", args=["github"]),
                "next_url": next_url,
            },
        )
        add_never_cache_headers(response)
        return response
