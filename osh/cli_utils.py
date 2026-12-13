"""Click helpers shared by the root CLI and command groups."""

import inspect
import json
import os
import sys

import click

from . import echo

# Set by the root ``--no-input`` flag; ``OSH_NO_INPUT`` works without it.
_no_input = False


def set_no_input(enabled):
    """Record whether interactive prompts are disabled for this process."""
    global _no_input
    _no_input = enabled


def no_input():
    """Return True when interactive prompts must not be shown.

    True when ``osh --no-input`` was passed or ``OSH_NO_INPUT`` is set to
    a truthy value (anything but empty, ``0``, ``false`` or ``no``).
    """
    if _no_input:
        return True
    return os.environ.get("OSH_NO_INPUT", "").strip().lower() not in (
        "",
        "0",
        "false",
        "no",
    )


class InputRequired(click.ClickException):
    """Raised when a command needs interactive input that is disabled.

    Exits with code 3 — distinct from 1 (error/abort) and 2 (usage) — so
    scripts and agents can tell "supply the missing input or flags" apart
    from an actual failure.
    """

    exit_code = 3


def require_input(what):
    """Raise :class:`InputRequired` when prompts are disabled.

    *what* names the decision being asked, e.g. ``"the 'Proceed?'
    confirmation"`` — it appears in the error message so the caller knows
    which flag or answer to supply.
    """
    if no_input():
        raise InputRequired(
            f"{what} requires interactive input, but input is disabled "
            "(--no-input / OSH_NO_INPUT)."
        )


def confirm_or_force(prompt, *, force, non_interactive_error, abort=True):
    """Confirm a destructive action gated by ``--force``.

    ``force=True`` is the explicit non-interactive approval. Otherwise a
    terminal asks *prompt*; a pipe fails with *non_interactive_error* so the
    caller knows to use ``--force``, and disabled input exits with code 3.
    With ``abort=False`` a negative answer returns False instead of aborting,
    letting callers skip one destructive step and continue.
    """
    if force:
        return True
    if no_input():
        raise InputRequired(
            f"Confirmation '{prompt}' requires interactive input, but input "
            "is disabled (--no-input / OSH_NO_INPUT). Re-run with --force "
            "to proceed without confirmation."
        )
    if not stdin_is_tty():
        raise click.ClickException(non_interactive_error)
    return click.confirm(prompt, default=False, abort=abort)


def stdin_is_tty():
    """Return True when stdin is an interactive terminal."""
    return sys.stdin.isatty()


def emit_json(payload):
    """Print *payload* as JSON on stdout for machine consumers.

    Commands with a ``--json`` flag call this instead of their usual
    ``echo``/``click.echo`` output, so agents get a stable shape to parse
    rather than human-oriented text.
    """
    click.echo(json.dumps(payload, indent=2))


def deprecated_option(*names, remove_in, instead=None):
    """Decorator marking click options as deprecated.

    Place it above the ``@click.option`` decorators it applies to; each
    named flag keeps working but prints a warning when used on the
    command line::

        @deprecated_option("--database", remove_in="3.0",
                           instead="pass the name as a positional argument")
        @click.option("-d", "--database", ...)
        @click.option("--force", ...)
        def run(self): ...

    *names* are option strings to match (``"--database"``); every option
    carrying one of them is marked. *remove_in* is the osh version that
    drops the option; *instead* tells the user what to use instead.
    """

    def decorator(func):
        for param in getattr(func, "__click_params__", []):
            opts = set(param.opts) | set(param.secondary_opts)
            matched = opts.intersection(names)
            if not matched:
                continue
            previous = param.callback

            def callback(ctx, param_, value, _previous=previous, _matched=matched):
                if (
                    ctx.get_parameter_source(param_.name)
                    == click.core.ParameterSource.COMMANDLINE
                ):
                    flags = "/".join(sorted(_matched))
                    message = f"{flags} is deprecated"
                    if instead:
                        message += f"; {instead}"
                    message += f" — will be removed in osh {remove_in}."
                    echo.warning(message, err=True)
                if _previous is not None:
                    return _previous(ctx, param_, value)
                return value

            param.callback = callback
        return func

    return decorator


class ExtensibleCommand(click.Command):
    """Click command delegating to a handler class.

    Parameters come from the handler's ``get_options()`` — or, for a
    group subcommand (*method* set), from the method's click decorators
    and ``<method>_options()`` hooks — looked up on the *effective* class
    at parse time, so extending plugins can inject options. The callback
    delegates to ``handler(ctx, **params).run()`` or ``.<method>()``.
    ``format_cli_help`` on the effective class appends extra help sections.

    The handler is a ``CommandHandler`` subclass (*handler*) or a
    qualified name (*handler_name*, resolved lazily through
    ``osh.handlers.resolve``).
    """

    handler = None
    handler_name = None
    method = None

    def __init__(self, *args, handler=None, handler_name=None, method=None, **kwargs):
        super().__init__(*args, **kwargs)
        if handler is not None:
            self.handler = handler
        if handler_name is not None:
            self.handler_name = handler_name
        if method is not None:
            self.method = method

    def _handler_cls(self):
        """Return the effective handler class, or ``None``."""
        if self.handler is not None:
            cls = self.handler
        elif self.handler_name is not None:
            from .handlers import resolve

            cls = resolve(self.handler_name)
        else:
            return None
        if self.method is not None:
            # Method-level extension targets keep their own lazy trigger:
            # ``extends = ["db.list"]`` imports the plugin only when the
            # ``db list`` command is composed. Aliases are targets too —
            # ``extends`` on any declared alias resolves to the same
            # subcommand.
            from .handlers import _alias_specs, _declared_name, _subcommand_methods
            from .utils.plugin_loader import ensure_declared

            name = _declared_name(cls)
            if name:
                attrs = _subcommand_methods(cls).get(self.method) or {}
                targets = {self.method}
                if attrs.get("name"):
                    targets.add(attrs["name"])
                targets.update(_alias_specs(attrs.get("aliases")))
                for target in targets:
                    ensure_declared("extends", f"{name}.{target}")
        return cls.effective()

    def get_params(self, ctx):
        """Append the handler's declared options to the base parameters."""
        params = [*super().get_params(ctx)]
        handler = self._handler_cls()
        if handler is None:
            return params
        if self.method is not None:
            params.extend(_method_params(handler, self.method))
        else:
            params.extend(
                param
                for param in handler.get_options()
                if isinstance(param, click.Parameter)
            )
        return params

    def format_help(self, ctx, formatter):
        """Write standard help followed by handler-provided sections."""
        super().format_help(ctx, formatter)
        handler = self._handler_cls()
        if handler is not None:
            handler.format_cli_help(formatter)


def handler_command(name, cls, *, hidden=None):
    """Build the ``click.Command`` exposing handler *cls* as *name*.

    *hidden* overrides the handler's ``_cli_hidden`` — used for
    compatibility aliases registered under extra names.
    """
    if hidden is None:
        hidden = cls._cli_hidden

    @click.pass_context
    def callback(ctx, **kwargs):
        cls(ctx, **{**ctx.params, **kwargs}).run()

    callback.__module__ = cls.__module__
    callback.__name__ = cls.__name__
    callback.__doc__ = inspect.getdoc(cls)

    return ExtensibleCommand(
        name=name,
        callback=callback,
        params=[],
        help=inspect.getdoc(cls),
        context_settings=cls._cli_context_settings,
        hidden=hidden,
        handler=cls,
    )


def show_overview(ctx, path, intro, entries, *, related=()):
    """Show selected commands without resolving their implementations."""
    formatter = ctx.make_formatter()
    formatter.write_text(intro)
    rows = []
    for args, description in entries:
        command = ctx.command.get_command(ctx, args.split()[0])
        if (command is not None and not command.hidden) or (
            command is None and isinstance(ctx.command, DefaultCommandGroup)
        ):
            rows.append((f"{path} {args}", description))
    rows.extend(related)
    if rows:
        with formatter.section("Common commands"):
            formatter.write_dl(rows)
    formatter.write_paragraph()
    formatter.write_text(f"Run {path} --help for all commands and options.")
    click.echo(formatter.getvalue().rstrip())


def handler_group(name, cls, *, overview=None):
    """Build the ``click.Group`` exposing handler *cls*'s subcommand methods.

    The class docstring is the group's help body. Each ``@subcommand``
    method becomes one command: its name comes from the marker's ``name``
    (defaulting to the method name), its ``--help`` body from the method
    docstring and its parameters from the method's click decorators plus
    an optional ``<method>_options()`` hook. ``aliases`` registers extra
    command names dispatching to the same method; each alias inherits
    the marker's attrs (``hidden`` included) unless the alias's own
    attrs override them — see :func:`osh.handlers._alias_specs`.

    *overview*, when given, is a ``ctx`` callback printed instead of help
    when the group is invoked with no subcommand.
    """
    from .handlers import _alias_specs, _subcommand_methods

    group = NaturalOrderGroup(name=name, help=inspect.getdoc(cls))
    if overview is not None:
        group.invoke_without_command = True
        group.no_args_is_help = False

        @click.pass_context
        def callback(ctx):
            if ctx.invoked_subcommand is None:
                overview(ctx)

        group.callback = callback
    for method, attrs in _subcommand_methods(cls).items():
        group.add_command(method_command(cls, method, attrs))
        for alias, alias_attrs in _alias_specs(attrs.get("aliases")).items():
            merged = {**attrs, "name": alias, **alias_attrs}
            group.add_command(method_command(cls, method, merged))
    return group


def handler_command_group(name, cls, *, group_cls=None, overview=None):
    """Build a ``DefaultCommandGroup`` running handler *cls* by default.

    *cls* is exposed as the group's default command — ``<name> [args]``
    behaves exactly like the plain handler command, while ``add_command``
    attaches subcommands/subgroups to the group (``osh init
    extra-addons``). *group_cls* overrides the group class for groups
    resolving subcommands dynamically (e.g. runtime names). *overview*,
    when given, is a ``ctx`` callback shown instead of the default
    command when the group is invoked with no arguments at all.
    """
    command = handler_command(name, cls)
    context_settings = {
        # Options are the default command's — the group must not reject
        # them before they are routed (``osh init docker``).
        "ignore_unknown_options": True,
        **(cls._cli_context_settings or {}),
    }

    @click.pass_context
    def callback(ctx, **_kwargs):
        # The group callback also runs when a subcommand is dispatched —
        # the default command only runs when nothing else was invoked.
        if ctx.invoked_subcommand is None:
            if overview is not None:
                return overview(ctx)
            # ``ctx.invoke(command)`` fills defaults from the command's
            # static ``params`` — empty for handler commands — without
            # running ``parse_args``, so options contributed dynamically
            # by ``get_params`` (merged runtime options) never bind.
            # Parse an empty arg list like the dispatched path does.
            sub_ctx = command.make_context("", [], parent=ctx)
            with sub_ctx:
                return sub_ctx.command.invoke(sub_ctx)

    callback.__module__ = cls.__module__
    callback.__name__ = cls.__name__
    callback.__doc__ = inspect.getdoc(cls)

    return (group_cls or DefaultCommandGroup)(
        name=name,
        command=command,
        callback=callback,
        help=inspect.getdoc(cls),
        context_settings=context_settings,
    )


def method_command(cls, method, attrs, handler=None):
    """Build the click command delegating to ``cls.<method>()``.

    *cls* supplies the method (docstring, decorators); *handler* — the
    named class to instantiate, defaulting to *cls* — controls which
    handler's effective composition runs, so a method added by an
    anonymous subclass still resolves through the named handler.
    """
    handler = handler or cls

    @click.pass_context
    def callback(ctx, **kwargs):
        getattr(handler(ctx, **{**ctx.params, **kwargs}), method)()

    callback.__module__ = cls.__module__
    callback.__name__ = f"{cls.__name__}.{method}"
    callback.__doc__ = inspect.getdoc(getattr(cls, method))

    return ExtensibleCommand(
        name=attrs.get("name", method),
        callback=callback,
        params=[],
        help=callback.__doc__,
        context_settings=attrs.get("context_settings") or handler._cli_context_settings,
        hidden=attrs.get("hidden", handler._cli_hidden),
        handler=handler,
        method=method,
    )


def _method_params(cls, method):
    """Return the click params of subcommand *method* on handler *cls*.

    ``@click.option``/``@click.argument`` decorators and
    ``<method>_options()`` hooks are concatenated per MRO level, base
    class first — so an extension's parameters append after the ones it
    extends, and hooks never call ``super()``.
    """
    params = []
    for klass in reversed(cls.__mro__):
        member = vars(klass).get(method)
        own = getattr(member, "__click_params__", None) or []
        params.extend(reversed(own))
        hook = vars(klass).get(f"{method}_options")
        if hook is not None:
            params.extend(hook.__get__(cls, cls)())
    return [param for param in params if isinstance(param, click.Parameter)]


class LazyCommand(click.Command):
    """Click command stub importing its real implementation on first use.

    Registered at startup from plugin metadata, so ``osh --help`` lists the
    command without evaluating plugin code — ``help``/``short_help`` come
    from the metadata. Any real use — parsing, executing, or rendering
    ``osh <cmd> --help`` — delegates to the loaded command's own
    ``make_context``, which owns everything downstream.
    """

    def __init__(self, name, loader, *, plugin=None, **kwargs):
        kwargs.setdefault("params", [])
        kwargs.setdefault("callback", lambda: None)
        super().__init__(name, **kwargs)
        self._loader = loader
        self._plugin = plugin
        self._resolved = None

    def load(self):
        """Import the plugin and return the real ``click.Command``."""
        if self._resolved is None:
            try:
                command = self._loader()
            except click.ClickException:
                raise
            except Exception as exc:
                src = f"plugin '{self._plugin}' " if self._plugin else ""
                raise click.ClickException(
                    f"Could not load {src}command '{self.name}': {exc}"
                ) from exc
            if not isinstance(command, click.Command):
                src = f"plugin '{self._plugin}' " if self._plugin else ""
                raise click.ClickException(
                    f"{src}did not provide a '{self.name}' command."
                )
            self._resolved = command
        return self._resolved

    def get_short_help_str(self, limit=45):
        """Return the resolved command's short help, or the metadata's."""
        if self._resolved is not None:
            return self._resolved.get_short_help_str(limit)
        return super().get_short_help_str(limit)

    def make_context(self, info_name, args, parent=None, **extra):
        # Delegation is the lazy import — the real command owns parsing,
        # help rendering and invocation from here on.
        return self.load().make_context(info_name, args, parent=parent, **extra)

    def invoke(self, ctx):
        # Safety net: ``ctx.command`` is only this stub when make_context
        # was bypassed.
        if ctx.command is self:
            return self.load().invoke(ctx)
        return ctx.command.invoke(ctx)


class LazyGroup(LazyCommand, click.Group):
    """Click group stub importing its real implementation on first use."""

    def get_command(self, ctx, cmd_name):
        """Return a subcommand of the resolved group, loading it first."""
        group = self.load()
        if isinstance(group, click.Group):
            return group.get_command(ctx, cmd_name)
        return None

    def list_commands(self, ctx):
        """List the resolved group's subcommands, loading it first."""
        group = self.load()
        if isinstance(group, click.Group):
            return group.list_commands(ctx)
        return []


class NaturalOrderGroup(click.Group):
    """Click group subclass that prints commands in the order declared.

    Also allows group-level options (e.g. ``-v``) to appear after the
    subcommand name, so they do not have to be redeclared on every command.

    Commands whose names are in ``plugin_commands`` — the
    ``{name: source}`` mapping assigned by ``cli.py`` after plugin
    registration — are listed in a separate help section, annotated with
    their source.
    """

    plugin_commands = {}

    def list_commands(self, ctx):  # noqa: D401
        return list(self.commands)  # retain insertion order

    def format_commands(self, ctx, formatter):
        """Print core commands and plugin commands in separate sections."""
        commands = []
        for name in self.list_commands(ctx):
            cmd = self.get_command(ctx, name)
            if cmd is None or cmd.hidden:
                continue
            commands.append((name, cmd))
        if not commands:
            return
        limit = formatter.width - 6 - max(len(name) for name, _ in commands)
        core_rows = []
        plugin_rows = []
        for name, cmd in commands:
            source = self.plugin_commands.get(name)
            help_text = cmd.get_short_help_str(
                limit - len(f" [{source}]") if source else limit
            )
            if source:
                help_text = f"{help_text} [{source}]".strip()
            if name in self.plugin_commands:
                plugin_rows.append((name, help_text))
            else:
                core_rows.append((name, help_text))
        if core_rows:
            with formatter.section("Commands"):
                formatter.write_dl(core_rows)
        if plugin_rows:
            with formatter.section("Plugin Commands"):
                formatter.write_dl(plugin_rows)

    def parse_args(self, ctx, args):
        """Move group-level options to the front so Click parses them first."""
        global_names = {
            name
            for param in self.params
            if isinstance(param, click.Option)
            for name in param.opts
        }

        def _is_global_token(arg):
            for name in global_names:
                if arg == name:
                    return True
                if name.startswith("--") and arg.startswith(f"{name}="):
                    return True
            return False

        head = []
        tail = list(args)
        i = 0
        while i < len(tail):
            if _is_global_token(tail[i]):
                head.append(tail.pop(i))
                # One-token options with ``--opt=value`` already include the value.
                if head[-1].startswith("--") and "=" in head[-1]:
                    continue
                # Otherwise the next token is the option's value.
                if i < len(tail):
                    head.append(tail.pop(i))
                continue
            i += 1
        return super().parse_args(ctx, head + tail)


class DefaultCommandGroup(NaturalOrderGroup):
    """A group that delegates non-subcommand args to a default command.

    Commands like ``osh init`` both run with their own arguments and host
    subgroups (``osh init extra-addons``). When the first remaining
    argument is a registered subcommand the group dispatches normally;
    anything else — a positional like ``19.0``, or options — is handed to
    the default command for its own parsing. With no arguments at all
    the group callback invokes the default command with its defaults.

    A token that is not a subcommand name is always the default
    command's argument — a misspelled subcommand becomes a positional,
    an unavoidable ambiguity since any string is a valid positional.
    """

    def __init__(self, *args, command=None, **kwargs):
        kwargs.setdefault("invoke_without_command", True)
        super().__init__(*args, **kwargs)
        self.default_command = command

    def resolve_command(self, ctx, args):
        """Dispatch to a subcommand, or hand all args to the default command."""
        if args and self.get_command(ctx, args[0]) is not None:
            return super().resolve_command(ctx, args)
        # The default command is not a named subcommand — an empty
        # invoked name keeps usage lines reading 'osh init ...' and is
        # truthy-checked nowhere ('' still differs from None for the
        # group callback's invoke guard).
        return "", self.default_command, args

    def format_help(self, ctx, formatter):
        """Show the default command's help, then the subcommand list."""
        self.default_command.format_help(ctx, formatter)
        self.format_commands(ctx, formatter)


def merge_options(options, extra):
    """Append click params from *extra* absent from *options* (by name).

    Commands such as ``osh init``/``osh stop`` merge runtime-provided
    options over their own; options shared by several runtimes (e.g.
    ``-e/--enterprise-source``) merge into one — the first wins.
    """
    seen = {param.name for param in options}
    for param in extra:
        if param.name not in seen:
            seen.add(param.name)
            options.append(param)
    return options


def param_values(handler, params):
    """Return ``{name: value}`` for click *params* bound on *handler*."""
    return {param.name: getattr(handler, param.name, None) for param in params}


def long_flag(param):
    """Return the ``--long`` spelling of a click *param*."""
    return next((o for o in param.opts if o.startswith("--")), param.opts[0])


def format_runtimes_section(formatter, runtimes):
    """Write a Runtimes help section listing each runtime name and description.

    *runtimes* maps names to runtime classes (read ``description``) or to
    plain description strings — the metadata form lets help render without
    importing runtime plugins.
    """
    if not runtimes:
        return
    records = [
        (
            name,
            (
                entry
                if isinstance(entry, str)
                else getattr(entry, "description", "") or ""
            ),
        )
        for name, entry in sorted(runtimes.items())
    ]
    with formatter.section("Runtimes"):
        formatter.write_dl(records)
