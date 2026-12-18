# -*- coding: utf-8 -*-
import os

import click
from pluggy import HookimplMarker
import discord
import traceback

from flaskbb.extensions import scheduler
from flaskbb.utils.helpers import render_template
from flask import current_app, url_for
from flask.cli import with_appcontext

from flask_login import current_user

from .features.servers_managment import tasks as _server_tasks  # noqa: F401
from .blueprint import hub
from .permissions import can_access_hub
from hub.features.karma.render import render_karma, render_post_rating
from hub.features.community_rating.render import render_community_rating
from hub.github import create_github_api
from .features.donations.utils import render_donations_label
from .features.donations.blueprint import donations
from .features.servers_managment.blueprint import servers_managment
from .features.whitelist.blueprint import whitelist
from .features.donations.qiwi_hook import register_webhooks_service
from .features.donations.boosty import register_boosty_jobs
from .features.donations.boosty.settings import PLUGIN_SETTINGS
from .features.donations.boosty import models as boosty_models  # noqa: F401
from .utils import get_byond_ckey, configs_path

from hub.features.development import commands, github_hook
from hub.features.development.blueprint import development

__version__ = "1.0.0"
SETTINGS = PLUGIN_SETTINGS


hookimpl = HookimplMarker("flaskbb")


@hookimpl
def flaskbb_extensions(app):
    app.config.from_pyfile(configs_path + "/hub.cfg")
    app.config.from_pyfile(configs_path + "/boosty.cfg", silent=True)
    app.githubApi = create_github_api()
    commands.register_commands()


@hookimpl
def flaskbb_cli(cli, app):
    @cli.command("boosty-purge-unsent-link-tokens")
    @with_appcontext
    def purge_unsent_link_tokens():
        """Delete all unused, unsent link tokens while delivery is stopped."""
        from .features.donations.boosty.service import cleanup_unsent_link_tokens

        deleted = cleanup_unsent_link_tokens(all_unsent=True, max_batches=None)
        click.echo("Removed {} unused, unsent Boosty link tokens.".format(deleted))


@hookimpl
def flaskbb_load_migrations():
    return os.path.join(os.path.dirname(__file__), "migrations")


@hookimpl
def flaskbb_load_translations():
    return os.path.join(os.path.dirname(__file__), "translations")


@hookimpl
def flaskbb_load_blueprints(app):
    app.register_blueprint(hub, url_prefix="/hub")
    app.register_blueprint(donations, url_prefix="/donations")
    app.register_blueprint(development, url_prefix="/development")
    app.register_blueprint(servers_managment, url_prefix="/servers_managment")
    app.register_blueprint(whitelist, url_prefix="/whitelist")

    #app.before_first_request(lambda: register_webhooks_service(app))


@hookimpl
def flaskbb_tpl_navigation_before():
    return render_template("hub/navigation_snippet.html")


@hookimpl
def flaskbb_jinja_directives(app):
    app.jinja_env.filters["can_access_hub"] = can_access_hub


@hookimpl
def flaskbb_tpl_post_menu_before(post):
    return render_post_rating(post)


@hookimpl
def flaskbb_tpl_post_author_info_after(user, post):
    return (render_karma(user) + render_community_rating(user))


@hookimpl
def flaskbb_tpl_profile_sidebar_stats(user):
    return (render_karma(user) + render_community_rating(user))


@hookimpl
def flaskbb_tpl_profile_contacts(user):
    return render_template(
        "features/profile_contacts.html",
        ckey=get_byond_ckey(user),
        ckey_hidden=(get_byond_ckey(current_user) is None))


@hookimpl
def flaskbb_tpl_user_nav_loggedin_before():
    return render_donations_label(current_user)

@hookimpl
def flaskbb_additional_setup(app, pluggy):
    with app.app_context():
        github_hook.register_github_webhooks()
        if scheduler.app is app:
            register_boosty_jobs(app)
