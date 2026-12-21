"""Keyboard-driven rendering of the owner setup draft."""

from prompt_toolkit.completion import PathCompleter
from prompt_toolkit.shortcuts import (
    button_dialog,
    checkboxlist_dialog,
    choice,
    input_dialog,
    message_dialog,
)
from prompt_toolkit.shortcuts import prompt as terminal_prompt

from akb.errors import AKBError
from akb.onboarding_copy import MODE_HELP, TOPIC_GROUPS


def edit(field, value, heading, interests, models):
    label = field["label"]
    kind = field["kind"]
    context = field.get("help", "")
    prompt = f"{heading}\n{label}" + (f"\n{context}" if context else "")
    if kind == "bool":
        return choice(prompt, options=[(True, "On"), (False, "Off")], default=bool(value))
    if kind in {"choice", "model"}:
        choices = field["choices"] if kind == "choice" else [(model, model) for model in models]
        if choices:
            choices = list(choices)
            if kind == "model":
                choices.append(("", "Enter a model name"))
            if field.get("key") == "mode":
                choices = [
                    (key, f"{description}  •  {MODE_HELP[key]}") for key, description in choices
                ]
            chosen = choice(prompt, options=choices, default=value)
            if chosen or chosen is None or kind == "choice":
                return chosen
    if kind == "retention":
        action = choice(
            prompt,
            options=[
                ("discard", "Delete original videos after media extraction"),
                ("keep", "Keep original videos indefinitely"),
                ("days", "Delete original videos after a selected duration"),
            ],
            default="days" if value and value.endswith("d") else value,
        )
        if action != "days":
            return action
        interval = choice(
            "Days before a video becomes eligible for storage cleanup",
            options=[
                ("7", "7 days"),
                ("30", "30 days"),
                ("90", "90 days"),
                ("365", "365 days"),
                ("", "Custom"),
            ],
            default="30",
        )
        if interval is None:
            return None
        if interval == "":
            interval = input_dialog(
                title=heading,
                text="Number of days",
                default=value[:-1] if value and value.endswith("d") else "30",
            ).run()
        if interval and interval.isdecimal() and int(interval) > 0:
            return f"{int(interval)}d"
        return None
    if kind == "multichoice":
        return checkboxlist_dialog(
            title=heading, text=label, values=field["choices"], default_values=value or []
        ).run()
    if kind == "topics" and field["key"] == "intelligence.scope":
        selected = list(value or [])
        groups = dict(TOPIC_GROUPS)
        while True:
            action = choice(
                "Choose interests by group. Space checks a topic.",
                options=[
                    *((name, name) for name in groups),
                    ("all", "Select all documented interests"),
                    ("clear", "Clear selections"),
                    ("custom", "Add your own interests"),
                    ("done", "Done"),
                ],
                default="done",
            )
            if action == "done":
                return selected
            if action is None:
                return None
            if action == "all":
                selected = list(dict.fromkeys([*interests, *selected]))
            elif action == "clear":
                selected = []
            elif action == "custom":
                selected = add_entries(heading, selected)
            else:
                group = groups[action]
                group_keys = {key for key, name in group}
                changed = checkboxlist_dialog(
                    title=action,
                    text="Space selects an interest.",
                    values=group,
                    default_values=[s for s in selected if s in group_keys],
                ).run()
                if changed is not None:
                    selected = [s for s in selected if s not in group_keys] + changed
    if kind == "topics":
        defaults = value or []
        topics = list(defaults)
        if not topics:
            return add_entries(heading, [])
        selected = checkboxlist_dialog(
            title=heading,
            text="Space selects a topic.",
            values=[(v, v) for v in topics],
            default_values=defaults,
        ).run()
        if selected is None:
            return None
        while True:
            custom = input_dialog(
                title=heading,
                text="Add a topic, or leave blank to finish.",
            ).run()
            if not custom or not custom.strip():
                return selected
            if custom.strip() not in selected:
                selected.append(custom.strip())
    default = str(value) if value is not None else ""
    if kind in {"folder", "file"}:
        raw = terminal_prompt(
            f"{label} (Tab completes paths): ",
            default=default,
            completer=PathCompleter(expanduser=True, only_directories=kind == "folder"),
            complete_while_typing=False,
        )
    else:
        raw = input_dialog(title=heading, text=context or label, default=default).run()
    if kind == "number" and raw is not None:
        if not raw.isdecimal():
            message_dialog(title=heading, text="Enter a whole number of zero or more.").run()
            return None
        return int(raw)
    return raw


def add_entries(title, values):
    selected = list(values)
    while True:
        entry = input_dialog(title=title, text="Add an entry, or leave blank to finish.").run()
        if not entry or not entry.strip():
            return selected
        if entry.strip() not in selected:
            selected.append(entry.strip())


def run(session, only=None, dry_run=False):
    from akb.setup_discovery import embedding_models, media_candidates

    description = session.describe(only)
    sections = description["sections"]
    original = description["values"]
    values = original.copy()
    if not description["existing"] and only is None:
        values["mode"] = "offline"
    position = 0
    advanced = set()
    models = []
    discovery = {}

    def changes():
        draft = {key: value for key, value in values.items() if original.get(key) != value}
        if values["agent_policy"]:
            if set(values["agent_grants"]) == set(
                description["agent_presets"][values["agent_policy"]]
            ):
                draft.pop("agent_grants", None)
            else:
                draft["agent_grants"] = values["agent_grants"]
        if not values["search.semantic"]:
            for key in ("search.embedding_model", "search.dimensions", "search.gpu"):
                draft.pop(key, None)
        if values["agent_client"] or values["agent_clients"]:
            draft["agent_scope"] = values["agent_scope"]
        if not description["existing"] and only is None:
            draft["mode"] = values["mode"]
        return draft

    while True:
        if position == len(sections):
            try:
                draft = changes()
                errors = session.validate_sections(draft) or session.prerequisites(draft)
                if errors:
                    message_dialog(
                        title="Check prerequisites", text="\n".join(errors.values())
                    ).run()
                    position = next(
                        (
                            i
                            for i, section in enumerate(sections)
                            if any(field["key"] in errors for field in section["fields"])
                        ),
                        len(sections) - 1,
                    )
                    continue
                report = session.preview(draft)
            except AKBError as exc:
                message_dialog(title="Review settings", text=str(exc)).run()
                position -= 1
                continue
            text = "\n".join(
                [
                    f"Configuration: {description['config']}",
                    f"Workspace: {report['summary']['paths'][0]}",
                    *report["actions"],
                ]
            )
            action = button_dialog(
                title="Review settings",
                text=text,
                buttons=[
                    ("Done" if dry_run else "Save settings", "save"),
                    ("View settings", "details"),
                    ("Edit a section", "edit"),
                    ("Cancel", None),
                ],
            ).run()
            if action == "save":
                if not dry_run:
                    try:
                        result = session.apply()
                    except AKBError as exc:
                        message_dialog(title="Settings were not saved", text=str(exc)).run()
                        continue
                    print("Settings saved.")
                    for pending in result["pending_actions"]:
                        print(f"Still to do: {pending}", result["action_errors"].get(pending, ""))
                    if result["semantic_enabled"]:
                        print("Run akb index embed to index existing notes for search by meaning.")
                return 0
            if action == "details":
                section_id = choice(
                    "View settings", options=[(s["id"], s["title"]) for s in sections]
                )
                if section_id is not None:
                    message_dialog(
                        title="Settings", text="\n".join(report["summary"][section_id])
                    ).run()
                continue
            if action != "edit":
                return 0
            chosen = choice(
                "Edit a section", options=[(i, s["title"]) for i, s in enumerate(sections)]
            )
            if chosen is not None:
                position = chosen
            continue
        section = sections[position]
        section_id = section["id"]
        heading = f"AKB Setup  {position + 1}/{len(sections)}  {section['title']}\n{section['intro']}\n{section['help']}"
        needs_discovery = section_id == "models" or (
            section_id == "intelligence" and values["mode"] != "offline"
        )
        if needs_discovery and not discovery:
            try:
                discovery = session.discover(changes())
                models = [item["id"] for item in discovery["models"]]
            except AKBError as exc:
                message_dialog(title="Detection unavailable", text=str(exc)).run()
        fields = [f for f in section["fields"] if section_id in advanced or not f["advanced"]]
        if section_id == "intelligence":
            provider_models = description["provider_model_fields"]
            fields = [
                field
                for field in fields
                if field["key"] not in provider_models.values()
                or field["key"] == provider_models.get(values["external"])
            ]
            if values["mode"] == "offline":
                fields = [f for f in fields if f["key"] == "mode"]
            elif values["mode"] == "fully_local":
                fields = [
                    f
                    for f in fields
                    if not f["key"].startswith("providers.allow_")
                    and f["key"] != "external"
                    and not (
                        f["key"].startswith("providers.")
                        and f["key"] != "providers.fallback"
                        and not f["key"].endswith("_model")
                    )
                ]
            if not values.get("providers.allow_unattended_external"):
                fields = [
                    f for f in fields if f["key"] != "providers.unattended_max_requests_per_day"
                ]
        elif section_id == "obsidian" and values["vault_mode"] == "skip":
            fields = [f for f in fields if f["key"] == "vault_mode"]
        elif section_id == "models" and not values["ocr.enabled"]:
            fields = [
                f for f in fields if not f["key"].startswith("ocr.") or f["key"] == "ocr.enabled"
            ]
        elif section_id == "permissions":
            fields = [
                f
                for f in fields
                if f["key"] != "agent_client"
                and (f["key"] != "agent_project" or values["agent_scope"] == "project")
            ]
        elif section_id == "telegram" and not values["telegram.enabled"]:
            fields = [f for f in fields if f["key"] == "telegram.enabled"]
        if section_id == "relevance" and not values["search.semantic"]:
            fields = [f for f in fields if f["key"] in {"search.scope", "search.semantic"}]
        choices = []
        if section_id == "topics":
            choices.append(
                ("@broad", "Replace both lists with editable broad interests and categories")
            )
        if section_id == "relevance" and values["search.semantic"]:
            choices.append(("@embed", "Choose a detected local embedding model"))
        if section_id == "models" and discovery:
            choices.append(("@reuse", "Reuse detected media files and environments"))
        for field in fields:
            value = values.get(field["key"])
            summary = (
                "On"
                if value is True
                else "Off"
                if value is False
                else dict(field["choices"]).get(value, value)
                if field["kind"] == "choice"
                else f"{len(value)} selected"
                if isinstance(value, list)
                else value
            )
            choices.append((field["key"], f"{field['label']}: {summary or 'Not set'}"))
        choices.extend(
            [
                ("@next", "Continue"),
                ("@back", "Back" if position else "Cancel"),
                ("@review", "Review settings"),
            ]
        )
        if any(f["advanced"] for f in section["fields"]):
            choices.append(
                (
                    "@advanced",
                    "Hide settings for this section"
                    if section_id in advanced
                    else "More settings for this section",
                )
            )
        if section_id in {"intelligence", "models", "storage", "paths"}:
            choices.append(("@discover", "Check installed tools and models"))
        if section_id == "intelligence" and values["mode"] != "offline":
            choices.append(("@routes", "Review providers and models"))
        chosen = choice(heading, options=choices, default="@next")
        if chosen is None or chosen == "@back" and position == 0:
            return 0
        if chosen == "@back":
            position -= 1
        elif chosen == "@next":
            position += 1
        elif chosen == "@advanced":
            if section_id in advanced:
                advanced.remove(section_id)
            else:
                advanced.add(section_id)
        elif chosen == "@review":
            position = len(sections)
        elif chosen in ("@embed", "@reuse"):
            try:
                config = session.feature_config(changes())
                if chosen == "@embed":
                    options = [
                        (n, {"search.embedding_model": n}) for n in embedding_models(config) or []
                    ]
                else:
                    options = [
                        (
                            item["label"] + " - " + next(iter(item["updates"].values())),
                            item["updates"],
                        )
                        for item in media_candidates(config, discovery["environment"])
                    ]
                if not options:
                    message_dialog(
                        title="Detection",
                        text="No compatible suggestions found. Enter the settings manually.",
                    ).run()
                    continue
                pick = choice(
                    "Choose a trusted local resource",
                    options=[(i, label) for i, (label, _) in enumerate(options)],
                )
                if pick is not None:
                    values.update(options[pick][1])
                    if "ocr.python" in options[pick][1]:
                        values["ocr.enabled"] = True
                    discovery = {}
            except AKBError as exc:
                message_dialog(title="Check settings", text=str(exc)).run()
        elif chosen == "@broad":
            values.update(description["broad_topics"])
        elif chosen == "@discover":
            try:
                discovery = session.discover(changes())
            except AKBError as exc:
                message_dialog(title="Detection unavailable", text=str(exc)).run()
                continue
            models = [item["id"] for item in discovery["models"]]
            environment = discovery["environment"]
            ollama = discovery["ollama"]
            detail = {
                "not_checked": "Local AI skipped.",
                "models_found": ", ".join(models),
                "no_models": "Connected. No models listed.",
                "unreachable": f"No response from {ollama['endpoint']}. Start Ollama or check its address.",
                "address_requires_review": "Use a loopback address to check the local server.",
            }
            lines = [
                "Ollama: " + detail[ollama["state"]],
                "Whisper: " + environment["whisper"]["detail"],
                "PaddleOCR: "
                + (
                    environment["ocr"]["interpreter"]
                    if environment["ocr"]["paddle_available"]
                    else "Packages unavailable in the selected Python environment."
                ),
                "GPU: "
                + (
                    ", ".join(gpu["name"] for gpu in discovery["hardware"]["nvidia_gpus"])
                    or "NVIDIA GPU not detected."
                ),
                *[f"{name}: {info['detail']}" for name, info in environment["tools"].items()],
            ]
            message_dialog(title="Installed tools and models", text="\n".join(lines)).run()
        elif chosen == "@routes":
            try:
                routes = session.route_preview(changes())
            except AKBError as exc:
                message_dialog(title="Check processing routes", text=str(exc)).run()
                continue
            message_dialog(
                title="Processing routes",
                text="\n".join(
                    f"{route['label']}: {route['provider_label']}, {route['model']}"
                    if route["enabled"]
                    else f"{route['label']}: Off"
                    for route in routes
                ),
            ).run()
        else:
            field = next(f for f in fields if f["key"] == chosen)
            value = edit(field, values.get(chosen), heading, description["interests"], models)
            if value is not None:
                values[chosen] = value
                if chosen == "agent_policy":
                    values["agent_grants"] = description["agent_presets"].get(
                        value, original["agent_grants"]
                    )
                    if value:
                        message_dialog(
                            title="Preset grants",
                            text=", ".join(values["agent_grants"]) or "No grants",
                        ).run()
                discovery = {}
