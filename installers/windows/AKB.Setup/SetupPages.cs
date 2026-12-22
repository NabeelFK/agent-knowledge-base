using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Media;
using System.Xml.Linq;

namespace AkbSetup;

public partial class SetupWindow
{
    private static TextBlock Wrapped(string text, double size = 14) =>
        new() { Text = text, TextWrapping = TextWrapping.Wrap, FontSize = size };

    private static void AddHelper(Panel host, string text)
    {
        var message = Wrapped(text, 13);
        message.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
        message.Margin = new Thickness(0, 4, 0, 4);
        host.Children.Add(message);
    }

    private static StackPanel Card(Panel host, string? title = null)
    {
        var body = new StackPanel { Margin = new Thickness(0, title is null ? 4 : 16, 0, 0) };
        host.Children.Add(body);
        if (title is not null)
        {
            var heading = Wrapped(title, 16);
            heading.FontWeight = FontWeights.SemiBold;
            heading.Margin = new Thickness(0, 0, 0, 4);
            body.Children.Add(heading);
        }
        return body;
    }

    private void Details(Panel host, string title, Action<Panel> add, bool align = false)
    {
        var area = new StackPanel { Margin = new Thickness(align ? 0 : 20, 0, 0, 4) };
        var panel = new Expander { Header = title, Content = area, Margin = new Thickness(0, 8, 0, 0),
            IsExpanded = openDetails.Contains(title) };
        if (align) panel.Padding = new(0);
        panel.Expanded += (_, _) => openDetails.Add(title);
        panel.Collapsed += (_, _) => openDetails.Remove(title);
        host.Children.Add(panel);
        add(area);
    }

    private static Button ActionButton(Panel panel, string text, Action action)
    {
        var button = new Button { Content = text, HorizontalAlignment = HorizontalAlignment.Left,
            Margin = new Thickness(0, 4, 8, 0) };
        button.Click += (_, _) => action();
        panel.Children.Add(button);
        return button;
    }

    private void WebLink(Panel panel, string label, string address) =>
        ActionButton(panel, label, () =>
        {
            try { Process.Start(new ProcessStartInfo(address) { UseShellExecute = true }); }
            catch (System.ComponentModel.Win32Exception) { Status.Text = "Could not open that page."; }
        }).Style = (Style)FindResource("Tertiary");

    private void CopyText(Panel panel, string label, string value) =>
        ActionButton(panel, label, () =>
        {
            try { Clipboard.SetText(value); Status.Text = "Copied."; }
            catch (System.Runtime.InteropServices.ExternalException) { Status.Text = "Clipboard unavailable. Try again."; }
        });

    private void FieldHelp(Panel panel, string label, string help)
    {
        var hint = new Button { Content = "ⓘ", Width = 32, MinHeight = 28,
            Padding = new Thickness(0), HorizontalAlignment = HorizontalAlignment.Left };
        hint.Style = (Style)FindResource("Tertiary");
        AutomationProperties.SetName(hint, $"About {label}");
        AutomationProperties.SetHelpText(hint, help);
        var tooltip = new ToolTip { Content = Wrapped(help, 13), MaxWidth = 320 };
        hint.ToolTip = tooltip;
        ToolTipService.SetInitialShowDelay(hint, 300);
        ToolTipService.SetShowDuration(hint, 15000);
        ToolTipService.SetShowsToolTipOnKeyboardFocus(hint, true);
        hint.LostKeyboardFocus += (_, _) => tooltip.IsOpen = false;
        hint.Click += (_, _) => tooltip.IsOpen = true;
        panel.Children.Add(hint);
    }

    private JsonElement Field(string key) => sections.SelectMany(s => s.GetProperty("fields").EnumerateArray())
        .First(f => Text(f, "key") == key);

    private string Current(string key) => Value(key).ToString();

    private void BuildPage(JsonElement section)
    {
        var id = Text(section, "id");
        var header = new DockPanel { LastChildFill = true, Margin = new(0, 0, 0, 4) };
        var help = new StackPanel();
        DockPanel.SetDock(help, Dock.Right);
        FieldHelp(help, Text(section, "title"), Text(section, "help"));
        header.Children.Add(help);
        var title = Wrapped(Text(section, "title"), 24);
        title.FontWeight = FontWeights.SemiBold;
        header.Children.Add(title);
        Page.Children.Add(header);
        var intro = Wrapped(Text(section, "intro"));
        intro.Margin = new Thickness(0, 4, 0, 12);
        Page.Children.Add(intro);
        if (id is "paths" or "topics" or "intelligence" ||
            id == "obsidian" && Current("vault_mode") == "existing" ||
            id == "permissions" && Current("agent_scope") == "project" && Strings(Value("agent_clients")).Length > 0)
            AddHelper(Page, "* Required when shown.");
        switch (id)
        {
            case "paths":
                AddHelper(Page, Text(section, "help"));
                AddField(Field("paths.workspace"), Card(Page));
                ShowDisk(Page);
                break;
            case "topics":
                AddHelper(Page, Text(section, "help"));
                ActionButton(Page, "Use broad interests and categories", () =>
                {
                    if (MessageBox.Show(this, "Replace both lists with editable suggestions across science, culture, technology, health and daily life?",
                        "Broad interests", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) != MessageBoxResult.Yes) return;
                    foreach (var item in description.GetProperty("broad_topics").EnumerateObject())
                        Remember(item.Name, Strings(item.Value));
                    Render();
                });
                AddField(Field("intelligence.scope"), Page);
                Details(Page, "Customize knowledge categories", area => AddField(Field("intelligence.categories"), area), align: true);
                break;
            case "relevance":
                RadioCards("search.scope", Page, new Dictionary<string, string>
                {
                    ["effective"] = "Show completed knowledge that is currently relevant. Explicit filters still apply.",
                    ["completed"] = "Include completed knowledge even if it was marked irrelevant. Unfinished items stay out."
                });
                SemanticSearch();
                break;
            case "intelligence":
                AiPage();
                break;
            case "models":
                MediaPage();
                break;
            case "storage":
                AddField(Field("retention.video"), Card(Page));
                ShowDisk(Page);
                if (discovery.ValueKind != JsonValueKind.Undefined)
                {
                    var hardware = discovery.GetProperty("hardware");
                    var ram = hardware.GetProperty("memory_total_mib");
                    var gpu = hardware.GetProperty("nvidia_gpus");
                    if (ram.ValueKind == JsonValueKind.Number)
                        AddHelper(Page, $"{ram.GetDouble() / 1024:0.#} GiB system memory.");
                    AddHelper(Page, gpu.GetArrayLength() > 0 ? Text(gpu[0], "name") : "NVIDIA GPU not detected.");
                }
                Details(Page, "Minimum resources for processing", area =>
                {
                    AddHelper(area, "* Required. AKB waits when free memory or disk space drops below these limits. Use 0 for a resource that needs no minimum.");
                    if (discovery.ValueKind != JsonValueKind.Undefined)
                    {
                        ActionButton(area, "Use suggested limits", () => _ = Execute(async () =>
                        {
                            foreach (var read in readFields) read();
                            var suggested = await client!.CallAsync("resources", ("draft", draft));
                            foreach (var number in suggested.EnumerateObject())
                            {
                                invalidText.Remove(number.Name);
                                localErrors.Remove(number.Name);
                                Remember(number.Name, number.Value.GetInt32());
                            }
                            Render();
                            Status.Text = "Suggested limits applied. Save to keep them.";
                        }));
                    }
                    else
                    {
                        ActionButton(area, "Check this computer", () => _ = Execute(CheckAgain));
                    }
                    foreach (var key in new[] {"watch.min_memory_mib", "watch.min_disk_mib", "watch.min_gpu_mib"})
                        AddField(Field(key), area);
                });
                break;
            case "obsidian":
                ObsidianPage();
                break;
            case "capture":
                CapturePage();
                break;
            case "telegram":
                PhonePage();
                break;
            case "permissions":
                AgentPage();
                break;
            case "tray":
                RadioCards("processing_schedule", Page, new Dictionary<string, string>
                {
                    ["login"] = "AKB collects new captures and processes the queue after you sign in.",
                    ["manual"] = "Captures wait until you start the monitor from the tray. It keeps running until you stop it.",
                    ["demand"] = "Captures wait until you run a scan or process a batch from the command line.",
                    ["keep"] = "Leave your sign-in registration as it is."
                });
                AddField(Field("tray.notifications"), Page);
                break;
        }
    }

    private void RadioCards(string key, Panel host, IReadOnlyDictionary<string, string> explanations,
        bool rerender = false)
    {
        var card = Card(host);
        foreach (var option in Field(key).GetProperty("choices").EnumerateArray())
        {
            var id = option[0].GetString()!;
            if (!description.GetProperty("existing").GetBoolean() &&
                (key == "mode" && id == "existing" ||
                 key is "vault_mode" or "processing_schedule" && id == "keep"))
                continue;
            var radio = new RadioButton { Content = Wrapped(option[1].GetString()!), GroupName = key,
                IsChecked = Current(key) == id, Margin = new Thickness(0, 4, 0, 0) };
            AutomationProperties.SetName(radio, option[1].GetString());
            card.Children.Add(radio);
            if (explanations.TryGetValue(id, out var detail))
            {
                var hint = Wrapped(detail, 13);
                hint.Margin = new Thickness(20, 2, 0, 8);
                hint.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
                card.Children.Add(hint);
                AutomationProperties.SetHelpText(radio, detail);
            }
            radio.Checked += (_, _) =>
            {
                if (key == "agent_policy")
                {
                    foreach (var read in readFields) read();
                    readFields.Clear();
                    draft.Remove("agent_grants");
                }
                Remember(key, id);
                if (rerender) _ = Execute(() => Navigate(shown));
            };
        }
    }

    private async Task FindEmbeddings()
    {
        var inputs = draft.Where(x => x.Key is "ollama.endpoint" or "search.embedding_model")
            .ToDictionary(x => x.Key, x => x.Value);
        var errors = await client!.CallAsync("validate", ("draft", inputs));
        foreach (var error in errors.EnumerateObject()) inputs.Remove(error.Name);
        embeddings = await client!.CallAsync("embeddings", ("draft", inputs));
    }

    private void SemanticSearch()
    {
        var area = Card(Page, "Optional semantic search");
        AddHelper(area, "Find related notes even when the words differ. An embedding model turns passages and questions into numbers for comparison. It does not write answers like a chat model.");
        AddField(Field("search.semantic"), area);
        if (Value("search.semantic").ValueKind != JsonValueKind.True) return;
        AddHelper(area, "Requires local Ollama and an installed embedding model, even with cloud AI. AKB does not download models. Build the index after saving. Word search stays available.");
        var names = embeddings.ValueKind == JsonValueKind.Array ? Strings(embeddings) : [];
        if (names.Length == 0)
            AddHelper(area, embeddings.ValueKind == JsonValueKind.Null ? "Start Ollama on this computer and check again." :
                "No embedding model verified. Install one in Ollama or enter an existing model ID below.");
        foreach (var name in names)
            ActionButton(area, $"Use detected model {name}", () =>
            {
                foreach (var read in readFields) read();
                Remember("search.embedding_model", name);
                Render();
            });
        AddField(Field("search.embedding_model"), area);
        AddHelper(area, "Required when enabled. Setup checks up to 24 local models. You can enter another installed ID manually.");
        ActionButton(area, "Check installed embedding models", () => _ = Execute(() => Navigate(shown)));
        Details(area, "Embedding options", options =>
        {
            AddField(Field("search.gpu"), options);
            AddField(Field("search.dimensions"), options);
        });
    }

    private void AiPage()
    {
        var explanations = description.GetProperty("mode_help").EnumerateObject()
            .ToDictionary(x => x.Name, x => x.Value.GetString()!);
        AddHelper(Page, "A working provider and compatible model are needed to check interests, interpret video frames when enabled, write knowledge notes and recheck processed content.");
        RadioCards("mode", Page, explanations, rerender: true);
        var mode = Current("mode");
        if (mode == "offline")
        {
            AddHelper(Page, "AKB keeps local Ollama defaults. AI tasks need a running Ollama installation and compatible model. Frame interpretation is turned off when you defer setup.");
            WebLink(Page, "Get Ollama", "https://ollama.com/download");
            return;
        }
        var local = UsesLocalModels(mode, routes);
        var cloud = UsesCloudModels(mode, routes);
        if (local)
        {
            var card = Card(Page, "Local models");
            var ollama = discovery.GetProperty("ollama");
            var running = Text(ollama, "state");
            AddHelper(card, running switch
            {
                "models_found" => "Ollama is running and connected.",
                "no_models" => "Ollama is running and connected. Download a model to get started.",
                "address_requires_review" => "Use a local Ollama address to check downloaded models.",
                _ when ollama.GetProperty("installed").GetBoolean() => "Ollama is installed. Start it, then check again.",
                _ => "AKB could not find a running Ollama installation."
            });
            ModelSelector(card, "Local model", "ollama.model", "ollama", vision: false);
            Details(card, "Advanced Ollama settings", area =>
            {
                AddField(Field("ollama.endpoint"), area);
                AddHelper(area, "Use 0 to free graphics memory after each request. This can help if you also read on-screen text using the GPU.");
                AddField(Field("ollama.keep_alive"), area);
            });
            ActionButton(card, "Check Ollama again", () => _ = Execute(CheckAgain));
            if (running is not "models_found" and not "no_models")
                WebLink(card, "Get Ollama", "https://ollama.com/download");
            if (running == "no_models" || running == "models_found" &&
                !discovery.GetProperty("models").EnumerateArray().Any(model =>
                    model.TryGetProperty("capabilities", out var reported) && Strings(reported).Contains("completion")))
            {
                AddHelper(card, "Choose an installed text generation model. Video frames also need image support.");
                WebLink(card, "Find a text and image model", "https://ollama.com/library/qwen3.5");
            }
        }
        if (cloud)
        {
            var card = Card(Page, "Cloud access");
            if (mode != "existing")
            {
                var service = new StackPanel { MaxWidth = 440, HorizontalAlignment = HorizontalAlignment.Left };
                service.SetBinding(WidthProperty, new System.Windows.Data.Binding(nameof(ActualWidth)) { Source = card });
                card.Children.Add(service);
                AddField(Field("external"), service);
            }
            var provider = mode == "existing" ? Text(routes[0], "automatic_provider") : Current("external");
            if (description.GetProperty("provider_model_fields").TryGetProperty(provider, out var modelField))
                ModelSelector(card, "Cloud model", modelField.GetString()!, provider, vision: false);
            var providers = discovery.GetProperty("environment").GetProperty("providers");
            var defaultAccess = providers.EnumerateArray().FirstOrDefault(item => Text(item, "provider") == provider);
            if (defaultAccess.ValueKind != JsonValueKind.Undefined && provider != "ollama")
                AddCloudAccess(card, provider, Text(routes[0], "automatic_provider") == provider
                    ? Text(routes[0], "automatic_label") : ProviderLabel(provider), defaultAccess);
            foreach (var group in routes.Where(r => Text(r, "provider") != provider && Text(r, "provider") != "ollama")
                .GroupBy(r => Text(r, "provider")))
            {
                var access = providers.EnumerateArray().FirstOrDefault(item => Text(item, "provider") == group.Key);
                if (access.ValueKind == JsonValueKind.Undefined) continue;
                var name = Text(group.First(), "provider_label");
                AddHelper(card, $"{name} also handles these tasks:");
                foreach (var assignment in group)
                    AddHelper(card, Text(assignment, "label"));
                AddCloudAccess(card, group.Key, name, access);
            }
            AddField(Field("providers.allow_external_images"), card);
            AddField(Field("providers.allow_external_reassessment"), card);
            AddField(Field("providers.allow_unattended_external"), card);
            if (Value("providers.allow_unattended_external").ValueKind == JsonValueKind.True)
                AddField(Field("providers.unattended_max_requests_per_day"), card);
        }
        var assignments = Card(Page, "Models used");
        AddHelper(assignments, mode == "hybrid"
            ? "Hybrid uses the cloud model for writing notes and the local model for other tasks by default."
            : "Tasks use the default provider and model unless you customize them.");
        RouteTable(assignments, editable: false);
        Details(assignments, "Customize providers and models", area => RouteTable(area, editable: true), align: true);
        Details(Page, "Frame analysis and fallback", area =>
        {
            AddField(Field("intelligence.vision"), area);
            AddField(Field("providers.fallback"), area);
            AddHelper(area, mode == "existing"
                ? "Following the saved configuration default stops and reports the error. Image and cloud permissions still apply."
                : "Hybrid tries the local model after a cloud failure by default. Local and Cloud stop and report the error. Image and cloud permissions still apply.");
        });
    }

    private string ProviderLabel(string provider) =>
        Field("external").GetProperty("choices").EnumerateArray()
            .Where(choice => choice[0].GetString() == provider)
            .Select(choice => choice[1].GetString()!).FirstOrDefault() ?? provider;

    private void AddCloudAccess(Panel host, string provider, string name, JsonElement access)
    {
        var api = Text(access, "provider_type") == "api";
        var auth = Text(access, "authenticated");
        AddHelper(host, api
            ? $"{name} uses an API key and separate billing. {AccessStatus(auth)}"
            : $"{name} uses an installed, signed-in client. {AccessStatus(auth)}");
        var guide = provider switch
        {
            "claude-cli" => "https://code.claude.com/docs/en/quickstart",
            "openai-api" => "https://platform.openai.com/api-keys",
            "anthropic-api" => "https://platform.claude.com/settings/keys",
            "gemini-api" => "https://aistudio.google.com/apikey",
            _ => ""
        };
        if (guide.Length != 0)
            WebLink(host, api ? $"Get a {name} key" : $"Install or sign in to {name}", guide);
        if (api && auth is "env_key_present" or "stored_key_present")
        {
            var scope = (Provider: provider, Workspace: Current("paths.workspace"));
            var check = new Button();
            host.Children.Add(check);
            void UpdateCheck()
            {
                var pending = checkingApiModels.Contains(scope);
                check.IsEnabled = !pending;
                check.Content = pending
                    ? "Checking account models…" : $"Check available models for {name}";
            }
            updateModelChecks[provider] = UpdateCheck;
            UpdateCheck();
            check.Click += async (_, _) =>
            {
                if (!checkingApiModels.Add(scope)) return;
                var setupSession = client;
                UpdateCheck();
                foreach (var read in readFields) read();
                var snapshot = new Dictionary<string, object?>(draft);
                try
                {
                    // The main client uses ordered request/response pairs. A separate
                    // session lets the user navigate while the account list is pending.
                    using var lookup = new SetupClient(python, config);
                    var found = await lookup.CallAsync("available_models", ("draft", snapshot), ("provider", provider));
                    if (setupSession != client || saved || !IsLoaded) return;
                    availableApiModels[scope] = Strings(found);
                    if (scope.Workspace != Current("paths.workspace")) return;
                    foreach (var selector in modelSelectors)
                        if (selector.Provider == provider) selector.Refresh();
                    if (!busy && updateModelChecks.ContainsKey(provider) && Status.Text.Length == 0)
                        Status.Text = availableApiModels[scope].Length == 0
                            ? "No matching model appeared in the account list. You can still enter an ID."
                            : "Models marked Account appeared in the API key's catalog.";
                }
                catch (Exception error) when (error is SetupRequestException or System.IO.IOException or
                    JsonException or TimeoutException or System.ComponentModel.Win32Exception)
                {
                    if (setupSession == client && scope.Workspace == Current("paths.workspace") &&
                        !busy && updateModelChecks.ContainsKey(provider))
                        Status.Text = $"Could not list {name} models. Check the key and connection. Your choices are unchanged.";
                }
                finally
                {
                    if (setupSession == client)
                    {
                        checkingApiModels.Remove(scope);
                        if (updateModelChecks.TryGetValue(provider, out var update)) update();
                    }
                }
            };
        }
    }

    private static string AccessStatus(string auth) => auth switch
    {
        "env_key_present" or "stored_key_present" => "API key detected. Connection unverified.",
        "credential_store_unavailable" => "Setup required. Credential Manager is unavailable.",
        "cli_session_unchecked" => "Client detected. Sign in if needed.",
        "unavailable" => "Setup required. Install the client and sign in.",
        _ => "Setup required. Add your API key after saving."
    };

    private void RouteTable(Panel host, bool editable)
    {
        var table = new Grid { Margin = new Thickness(0, 8, 0, 0) };
        Button? resetAll = null;
        void ShowResetAll() => resetAll ??= ActionButton(host, "Reset all task overrides", () => ResetRoutes(routes));
        if (editable && routes.Any(r => r.GetProperty("overridden").GetBoolean() ||
            editingModel.Contains($"providers.{Text(r, "operation")}_model")))
            ShowResetAll();
        table.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1.35, GridUnitType.Star) });
        table.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        table.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
        host.Children.Add(table);
        table.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        Cell(table, Wrapped("Task"), 0, 0);
        Cell(table, Wrapped("Provider"), 0, 1);
        Cell(table, Wrapped("Model"), 0, 2);
        for (var i = 0; i < routes.Length; i++)
        {
            var route = routes[i];
            var row = i + 1;
            var op = Text(route, "operation");
            table.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            var task = new StackPanel();
            var name = Wrapped(Text(route, "label"));
            name.FontWeight = FontWeights.SemiBold;
            task.Children.Add(name);
            var enabled = route.GetProperty("enabled").GetBoolean();
            var overridden = route.GetProperty("overridden").GetBoolean();
            var blocked = Text(route, "blocked");
            AddHelper(task, overridden ? "Custom assignment" : "Uses default");
            if (!enabled) AddHelper(task, "Intentionally disabled");
            else if (blocked.Length > 0) AddHelper(task, blocked);
            else AddHelper(task, RouteReadiness(route));
            Button? reset = null;
            void ShowReset()
            {
                reset ??= ActionButton(task, "Reset to default", () => ResetRoutes([route]));
                ShowResetAll();
            }
            if (editable && (overridden || editingModel.Contains($"providers.{op}_model"))) ShowReset();
            Cell(table, task, row, 0);
            if (!editable)
            {
                Cell(table, Wrapped(route.GetProperty("enabled").GetBoolean() ? Text(route, "provider_label") : "Off"), row, 1);
                Cell(table, Wrapped(route.GetProperty("enabled").GetBoolean() ? Text(route, "model") : "—"), row, 2);
                continue;
            }
            var provider = new ComboBox { DisplayMemberPath = nameof(Choice.Name), SelectedValuePath = nameof(Choice.Id),
                VerticalAlignment = VerticalAlignment.Top };
            var routeKey = $"providers.{op}";
            var available = Field(routeKey).GetProperty("choices").EnumerateArray()
                .Select(v => new Choice(v[0].GetString()!, v[1].GetString()!))
                .Where(c => Current("mode") != "fully_local" || c.Id is "" or "ollama").ToList();
            available[0] = new Choice("", $"Default ({Text(route, "automatic_label")})");
            if (Current("mode") != "fully_local" && available.All(a => a.Id != Current(routeKey)))
                available.Add(new Choice(Current(routeKey), Text(route, "provider_label")));
            provider.ItemsSource = available;
            provider.SelectedValue = available.Any(c => c.Id == Current(routeKey)) ? Current(routeKey) : "";
            AutomationProperties.SetName(provider, $"{Text(route, "label")} provider");
            Cell(table, provider, row, 1);
            var modelKey = $"providers.{op}_model";
            var modelGroup = new StackPanel();
            var id = Text(route, "provider");
            var inherited = Text(route.GetProperty("defaults"), id);
            ModelSelector(modelGroup, $"{Text(route, "label")} model", modelKey, id,
                vision: op == "vision", inherited: inherited, showLabel: false, onCustom: ShowReset);
            Cell(table, modelGroup, row, 2);
            provider.SelectionChanged += (_, _) =>
            {
                Remember(routeKey, provider.SelectedValue as string ?? "");
                _ = Execute(ChangeModelProvider);
            };
        }
    }

    private void ResetRoutes(IEnumerable<JsonElement> selected) => _ = Execute(async () =>
    {
        foreach (var read in readFields) read();
        readFields.Clear();
        foreach (var route in selected)
        {
            var key = $"providers.{Text(route, "operation")}";
            Remember(key, "");
            Remember(key + "_model", "");
            ClearModelEditor(key + "_model");
            foreach (var cached in suspendedModels.Keys.Where(k => k.Key == key + "_model").ToArray())
                suspendedModels.Remove(cached);
        }
        await Navigate(shown);
    });

    private static void Cell(Grid table, FrameworkElement control, int row, int column)
    {
        control.Margin = new Thickness(0, 4, 8, 6);
        Grid.SetRow(control, row);
        Grid.SetColumn(control, column);
        table.Children.Add(control);
    }

    private async Task CheckAgain()
    {
        foreach (var read in readFields) read();
        await LoadDiscovery(force: true);
        await Navigate(shown);
        Status.Text = "Detection results updated.";
    }

    private void ShowDisk(Panel panel)
    {
        if (locations.ValueKind == JsonValueKind.Undefined) return;
        var disk = locations.GetProperty("free_bytes");
        AddHelper(panel, disk.ValueKind == JsonValueKind.Number
            ? $"{disk.GetDouble() / (1024 * 1024 * 1024):0.0} GiB available at the selected workspace location."
            : "Free space is unavailable for this location.");
        ActionButton(panel, "Check free space", () => _ = Execute(async () =>
        {
            foreach (var read in readFields) read();
            var paths = draft.Where(item => item.Key == "paths.workspace").ToDictionary();
            var issues = await client!.CallAsync("validate", ("draft", paths), ("section", "paths"));
            if (issues.TryGetProperty("paths.workspace", out var issue))
            {
                if (fieldControls.TryGetValue("paths.workspace", out var field))
                    SetError(field.Error, issue.GetString()!);
                Status.Text = "Choose a valid workspace folder before checking free space.";
                return;
            }
            await Navigate(shown);
        }));
    }

    private void ObsidianPage()
    {
        RadioCards("vault_mode", Page, new Dictionary<string, string>
        {
            ["existing"] = "Select a vault folder you already use.",
            ["create"] = $"Start a vault at {Text(description, "default_vault")}, or choose another folder.",
            ["skip"] = "Keep using AKB without writing notes to an Obsidian vault.",
            ["keep"] = "Leave the saved vault setting in place."
        }, rerender: true);
        if (Current("vault_mode") != "skip")
        {
            var card = Card(Page);
            AddField(Field("paths.vault"), card);
            if (Current("vault_mode") == "create")
                AddHelper(card, "Setup adds missing AKB folders and templates. Existing notes and templates stay in place.");
            else
                AddField(Field("init_vault"), card);
            AddField(Field("service.write_note"), card);
            if (Current("vault_mode") == "existing")
                ActionButton(card, "Find vaults known to Obsidian", () => _ = Execute(async () =>
                {
                    var vaults = await client!.CallAsync("obsidian_vaults");
                    if (vaults.GetArrayLength() == 0)
                    {
                        Status.Text = "No vaults were listed by Obsidian. Use Browse to select a folder.";
                        return;
                    }
                    var list = new ComboBox { ItemsSource = vaults.EnumerateArray().Select(v => v.GetString()!).ToArray() };
                    AutomationProperties.SetName(list, "Vaults known to Obsidian");
                    card.Children.Add(list);
                    list.SelectionChanged += (_, _) => _ = Execute(async () =>
                    {
                        foreach (var read in readFields) read();
                        readFields.Clear();
                        Remember("paths.vault", list.SelectedItem?.ToString());
                        await Navigate(shown);
                    });
                }));
        }
        WebLink(Page, "Obsidian downloads", "https://obsidian.md/download");
    }

    private void CapturePage()
    {
        AddHelper(Page, Text(sections[shown], "help"));
        var card = Card(Page, "Install the browser extension");
        var extension = Text(locations, "extension");
        AddHelper(card, "1. Paste your browser’s extensions address into its address bar.");
        var browsers = new WrapPanel();
        card.Children.Add(browsers);
        CopyText(browsers, "Copy Chrome address", "chrome://extensions");
        CopyText(browsers, "Copy Edge address", "edge://extensions");
        CopyText(browsers, "Copy Brave address", "brave://extensions");
        AddHelper(card, "2. Turn on Developer mode, choose Load unpacked, and select the extension installation folder below.");
        PathValue(card, extension, "browser extension installation folder");
        AddHelper(card, "3. Open Send to AKB, choose Options, and save its capture location.");
        var folder = Card(Page, "Where captures are saved");
        AddHelper(folder, "4. In AKB, use the same folder you see in the extension’s Options.");
        AddField(Field("capture.directory"), folder);
        var suggested = System.IO.Path.Combine(Text(locations, "downloads"), "AKB Capture");
        AddHelper(folder, "Suggested capture folder in Downloads");
        PathValue(folder, suggested, "suggested capture folder");
        ActionButton(folder, "Use suggested capture folder", () => _ = Execute(async () =>
        {
            foreach (var read in readFields) read();
            readFields.Clear();
            Remember("capture.directory", suggested);
            await Navigate(shown);
        }));
        AddField(Field("media.automatic_download"), folder);
        AddHelper(folder, "Applies to supported public Instagram Reels and TikTok videos.");
    }

    private void PhonePage()
    {
        AddField(Field("telegram.enabled"), Card(Page));
        if (Value("telegram.enabled").ValueKind != JsonValueKind.True)
        {
            AddHelper(Page, "Sharing to AKB through Telegram requires a paired bot.");
            return;
        }
        AddHelper(Page, Text(sections[shown], "help"));
        var first = Card(Page, "1. Install Telegram");
        var downloads = new WrapPanel();
        first.Children.Add(downloads);
        AddQr(downloads, "iPhone and iPad", "telegram-iphone.svg", "https://telegram.org/dl/ios");
        AddQr(downloads, "Android", "telegram-android.svg", "https://telegram.org/dl/android");
        var second = Card(Page, "2. Create your bot");
        AddHelper(second, "Send /newbot to the verified BotFather and follow its instructions.");
        WebLink(second, "Open BotFather", "https://t.me/BotFather");
        Details(second, "Enter an account ID you already know", area => AddField(Field("telegram.user_id"), area));
        var share = Card(Page, "3. Pair and share");
        AddHelper(share, "Finish pairing after you save. Then choose Share in a phone app, select Telegram and send the item to your bot.");
        Details(share, "Send to AKB iPhone Shortcut", area =>
        {
            var row = new WrapPanel { Margin = new(0, 4, 0, 0) };
            area.Children.Add(row);
            var image = QrImage("Send to AKB iPhone Shortcut", "iphone-shortcut.svg");
            if (image is not null)
            {
                image.Margin = new(0, 0, 20, 8);
                row.Children.Add(image);
            }
            var guidance = new StackPanel { Width = 250, VerticalAlignment = VerticalAlignment.Center };
            AddHelper(guidance, "Add the shortcut and enter your bot’s username. Then use Send to AKB from the Share menu.");
            WebLink(guidance, "Open iPhone Shortcut", "https://www.icloud.com/shortcuts/de6b2a3e43154de79385f88c6b302942");
            row.Children.Add(guidance);
        });
    }

    private void AddQr(Panel host, string label, string file, string address)
    {
        var group = new StackPanel { Width = 196, Margin = new Thickness(0, 8, 8, 0) };
        host.Children.Add(group);
        if (QrImage(label, file) is { } image) group.Children.Add(image);
        var link = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Center };
        group.Children.Add(link);
        WebLink(link, label, address);
    }

    private static Image? QrImage(string label, string file)
    {
        var asset = Application.GetResourceStream(new Uri($"pack://application:,,,/AKB.Setup;component/Qrs/{file}"));
        if (asset is null) return null;
        using var stream = asset.Stream;
        var svg = XElement.Load(stream);
        var bounds = svg.Attribute("viewBox")!.Value.Split(' ')
            .Select(n => double.Parse(n, CultureInfo.InvariantCulture)).ToArray();
        var drawing = new DrawingGroup();
        var quietZone = new Rect(bounds[0] - 2, bounds[1] - 2, bounds[2] + 4, bounds[3] + 4);
        drawing.Children.Add(new GeometryDrawing(Brushes.White, null,
            new RectangleGeometry(quietZone)));
        foreach (var path in svg.Elements().Where(e => e.Name.LocalName == "path"))
            drawing.Children.Add(new GeometryDrawing(Brushes.Black, null, Geometry.Parse(path.Attribute("d")!.Value)));
        var image = new Image { Source = new DrawingImage(drawing), Width = quietZone.Width * 4,
            Height = quietZone.Height * 4, HorizontalAlignment = HorizontalAlignment.Center,
            SnapsToDevicePixels = true };
        AutomationProperties.SetName(image, $"QR code for {label}");
        RenderOptions.SetEdgeMode(image, EdgeMode.Aliased);
        return image;
    }

    private void AgentPage()
    {
        AddHelper(Page, Text(sections[shown], "help"));
        var clients = Card(Page, "Which agents should connect?");
        AddField(Field("agent_clients"), clients);

        var where = Card(Page, "Where should AKB be available?");
        AddField(Field("agent_scope"), where);
        var scope = Current("agent_scope");
        if (scope == "project")
        {
            AddField(Field("agent_project"), where);
            AddHelper(where, "AKB writes settings in this project. Your client may ask you to trust the project before the connection works.");
        }
        else if (scope == "user")
        {
            AddHelper(where, "AKB writes settings for your Windows account. A connection already set up inside a project may take priority there.");
        }
        else
        {
            AddHelper(where, "AKB will leave existing client settings as they are.");
        }
        if (scope != "skip")
        {
            var check = new WrapPanel();
            where.Children.Add(check);
            var results = new StackPanel();
            ActionButton(check, scope == "user" ? "Check my account’s connections" : "Check project connections",
                () => _ = Execute(async () =>
                {
                    foreach (var read in readFields) read();
                    results.Children.Clear();
                    var project = Current("agent_project");
                    if (scope == "project" && (!System.IO.Path.IsPathFullyQualified(project) || !System.IO.Directory.Exists(project)))
                    {
                        SetError(fieldControls["agent_project"].Error, "Choose an existing project folder.");
                        fieldControls["agent_project"].Input.Focus();
                        return;
                    }
                    var selection = Strings(Value("agent_clients"));
                    var labels = Field("agent_clients").GetProperty("choices").EnumerateArray()
                        .ToDictionary(item => item[0].GetString()!, item => item[1].GetString()!);
                    Status.Text = "Checking saved client settings…";
                    var state = await client!.CallAsync("agent_status", ("scope", scope), ("project", project),
                        ("clients", selection.Length == 0 ? labels.Keys.ToArray() : selection));
                    foreach (var entry in state.EnumerateObject())
                        ReviewRow(results, labels[entry.Name], ConnectionState(entry.Value.GetString()!));
                    Status.Text = "Checked saved settings. Open the client to test its connection.";
                }));
            where.Children.Add(results);
            if (scope == "project" && fieldControls["agent_project"].Input is TextBox input)
                input.TextChanged += (_, _) =>
                {
                    results.Children.Clear();
                    SetError(fieldControls["agent_project"].Error, "");
                };
        }
        Details(where, "Connect another MCP client", area =>
        {
            AddHelper(area, "In your client's MCP settings, add a local server and enter this program and its arguments.");
            ReviewRow(area, "Program", python, path: true);
            var args = JsonSerializer.Serialize(new[] { "-m", "akb", "--config", config, "mcp" });
            ReviewRow(area, "Arguments", args, path: true);
            var actions = new WrapPanel();
            area.Children.Add(actions);
            CopyText(actions, "Copy executable", python);
            CopyText(actions, "Copy arguments", args);
            CopyText(actions, "Copy PowerShell command",
                $"& '{python.Replace("'", "''")}' -m akb --config '{config.Replace("'", "''")}' mcp");
        });

        var access = Card(Page, "What can agents do?");
        AddHelper(access, "Registration lets selected clients find AKB automatically. Access depends on the permissions you choose here.");
        var explanations = description.GetProperty("agent_help").EnumerateObject()
            .ToDictionary(x => x.Name, x => x.Value.GetString()!);
        var count = Strings(original["agent_grants"]).Length;
        explanations[""] = count == 0 ? "Agents currently have no access." : $"Keep the {count} permissions already granted.";
        RadioCards("agent_policy", access, explanations, rerender: true);
        if (Current("agent_policy") == "knowledge-worker")
            Details(access, "Permissions in this preset", area =>
            {
                foreach (var grant in Strings(description.GetProperty("agent_presets").GetProperty("knowledge-worker")))
                    AddHelper(area, grant + " — " + Text(description.GetProperty("permission_help"), grant));
            });
        Details(access, "Individual permissions", area =>
        {
            AddHelper(area, "Choose exactly what agents can do. Download, processing and deletion safeguards still apply.");
            AddField(Field("agent_grants"), area);
        });

        var consult = Card(Page, "When should agents consult AKB?");
        AddHelper(consult, "Controls when connected agents are encouraged to search existing knowledge. This does not grant extra permissions or allow edits, downloads or processing. You can always ask an agent to skip AKB.");
        var consultHelp = description.GetProperty("consultation_help").EnumerateObject()
            .ToDictionary(x => x.Name, x => x.Value.GetString()!);
        RadioCards("agents.consultation_policy", consult, consultHelp);
        AddHelper(consult, "Saving updates managed agent skills for this configuration. Restart open agent sessions so updated instructions take effect.");
    }

    private static string ConnectionState(string state) => state switch
    {
        "configured" => "Configured. Restart the client to verify access.",
        "scope_conflict" => "AKB is also set up elsewhere. Check the client settings.",
        "different_workspace" => "Already points to another AKB setup",
        "conflict" => "Existing AKB settings need review",
        "unreadable" => "Could not read client settings",
        "custom_settings" => "Custom settings location. Use the manual connection steps.",
        "not_configured" => "Not configured. Select this client to register it on save.",
        _ => "Registration unknown. Check the client MCP settings."
    };

    private void AddReview()
    {
        var titleBlock = Wrapped("Review your setup", 24);
        titleBlock.FontWeight = FontWeights.SemiBold;
        ReviewHost.Children.Add(titleBlock);
        var tabs = new TabControl { Margin = new(0, 8, 0, 0),
            Style = (Style)FindResource("ReviewTabs") };
        Grid.SetRow(tabs, 1);
        ReviewHost.Children.Add(tabs);
        var summary = preview.GetProperty("summary");
        var categories = preview.GetProperty("review_topics");
        var groups = new (string Title, string[] Sections)[]
        {
            ("General", ["paths", "topics", "relevance"]),
            ("AI & media", ["intelligence", "models"]),
            ("Storage", ["storage", "obsidian"]),
            ("Capture", ["capture", "telegram"]),
            ("Agents & background", ["permissions", "tray"])
        };
        foreach (var (label, group) in groups)
        {
            var contents = new StackPanel { Margin = new(4, 6, 8, 12) };
            var scroll = new ScrollViewer { Content = contents, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                Padding = new(2, 2, 6, 2), HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled };
            tabs.Items.Add(new TabItem { Header = label, Content = scroll,
                Style = (Style)FindResource("ReviewTab") });
            foreach (var id in group)
            {
                var index = Array.FindIndex(sections, item => Text(item, "id") == id);
                var title = Text(sections[index], "title");
                var section = Card(contents);
                if (id != group[0])
                {
                    var divider = new Border { BorderThickness = new(0, 1, 0, 0), Margin = new(0, 0, 0, 4) };
                    divider.SetResourceReference(Border.BorderBrushProperty, "Outline");
                    section.Children.Add(divider);
                }
                var heading = new DockPanel { Margin = new(0, 8, 0, 4) };
                var edit = new Button { Content = "Edit", Margin = new(4, 3, 4, 3), VerticalAlignment = VerticalAlignment.Center };
                DockPanel.SetDock(edit, Dock.Right);
                edit.Style = (Style)FindResource("Tertiary");
                AutomationProperties.SetName(edit, $"Edit {title}");
                heading.Children.Add(edit);
                var name = Wrapped(title, 16);
                name.FontWeight = FontWeights.SemiBold;
                name.SetResourceReference(TextBlock.ForegroundProperty, "Ink");
                name.VerticalAlignment = VerticalAlignment.Center;
                heading.Children.Add(name);
                section.Children.Add(heading);
                edit.Click += (_, _) => _ = Execute(async () =>
                {
                    editingReview = true;
                    await Navigate(index);
                });
                var lines = Strings(summary.GetProperty(id));
                if (id == "topics")
                {
                    foreach (var category in categories.EnumerateObject())
                    {
                        section.Children.Add(new Label { Content = category.Name });
                        var chips = new WrapPanel();
                        section.Children.Add(chips);
                        foreach (var topic in Strings(category.Value))
                        {
                            var tag = new Border { Child = Wrapped(TopicLabel(topic), 13), Padding = new(8, 4, 8, 4),
                                Margin = new(0, 0, 4, 4), CornerRadius = new(4), MaxWidth = 260 };
                            tag.SetResourceReference(Border.BackgroundProperty, "Panel");
                            chips.Children.Add(tag);
                        }
                    }
                    continue;
                }
                if (id == "intelligence" && preview.GetProperty("processing_later").GetBoolean())
                {
                    ReviewRow(section, "AI setup", "Deferred");
                    AddHelper(section, lines[1]);
                    Details(section, "Local defaults and permissions", area =>
                    {
                        foreach (var line in lines.Skip(2)) ReviewLine(area, line);
                    });
                    continue;
                }
                if (id == "intelligence")
                {
                    foreach (var route in preview.GetProperty("routes").EnumerateArray())
                    {
                        var taskLabel = Text(route, "label");
                        var status = RouteReadiness(route);
                        var assignment = $"{Text(route, "provider_label")} \u00b7 {Text(route, "model")}";
                        var kind = route.GetProperty("overridden").GetBoolean() ? "Custom assignment" : "Uses default";
                        ReviewRow(section, taskLabel, route.GetProperty("enabled").GetBoolean()
                            ? $"{assignment}\n{kind}\n{status}" : status);
                    }
                    lines = lines.Where(line => !preview.GetProperty("routes").EnumerateArray()
                        .Any(route => line.StartsWith(Text(route, "label") + ": ", StringComparison.Ordinal))).ToArray();
                }
                if (id == "models")
                {
                    var media = preview.GetProperty("media_readiness");
                    foreach (var item in media.EnumerateObject())
                        ReviewRow(section, item.Name, item.Value.GetString()!);
                    Details(section, "Tool and model details", area =>
                    {
                        foreach (var line in lines) ReviewLine(area, line);
                    });
                    continue;
                }
                if (id == "permissions")
                {
                    var registered = preview.GetProperty("agent_registration");
                    var grants = lines.Skip(1).Where(line => line.EndsWith('.')).ToArray();
                    var consultation = lines.FirstOrDefault(line => line.StartsWith("Consultation policy: ", StringComparison.Ordinal));
                    ReviewRow(section, "Agent access", lines[0]);
                    if (consultation is not null)
                        ReviewRow(section, "Consultation policy", consultation["Consultation policy: ".Length..]);
                    if (lines[0] == "Disabled" && registered.EnumerateObject().Any())
                        AddHelper(section, "Clients can find AKB after registration. Agents have no permission to read your knowledge.");
                    if (registered.EnumerateObject().Any())
                    {
                        ReviewRow(section, "Connection scope", Current("agent_scope") == "user" ? "Across your projects" : "One project");
                        if (Current("agent_scope") != "user")
                            ReviewRow(section, "Project folder", Current("agent_project"), path: true);
                        var labels = Field("agent_clients").GetProperty("choices").EnumerateArray()
                            .ToDictionary(item => item[0].GetString()!, item => item[1].GetString()!);
                        foreach (var entry in registered.EnumerateObject())
                            ReviewRow(section, labels[entry.Name], ConnectionState(entry.Value.GetString()!));
                    }
                    else ReviewRow(section, "Registration", "Intentionally skipped");
                    if (grants.Length > 0)
                        Details(section, $"View {grants.Length} permissions", area =>
                        {
                            foreach (var grant in grants) AddHelper(area, grant);
                        });
                    continue;
                }
                if (id is "paths" or "obsidian" or "capture")
                {
                    ReviewRow(section, id switch { "paths" => "Knowledge folder", "obsidian" => "Vault", _ => "Capture folder" },
                        lines[0].StartsWith("Capture folder:") ? "Disabled" : lines[0], path: IsReviewPath(lines[0]),
                        alignPath: id == "paths");
                    lines = lines.Skip(1).ToArray();
                }
                var inactive = new List<string>();
                var localOnly = id == "intelligence" && lines.Contains("Cloud processing: Off");
                foreach (var line in lines)
                    if (id == "intelligence" && (line.EndsWith(": Off", StringComparison.Ordinal) ||
                        localOnly && line.StartsWith("If a cloud provider fails:", StringComparison.Ordinal)))
                        inactive.Add(line);
                    else if (id == "permissions" && line.EndsWith('.') && !line.Contains("folder:"))
                        inactive.Add(line);
                    else ReviewLine(section, line);
                if (inactive.Count != 0)
                    Details(section, id == "permissions" ? "Permission details" : "Inactive options", area =>
                    {
                        foreach (var line in inactive) ReviewLine(area, line);
                    });
            }
        }
        tabs.SelectedIndex = reviewTab;
        tabs.SelectionChanged += (_, args) =>
        {
            if (!ReferenceEquals(args.Source, tabs) || tabs.SelectedIndex < 0) return;
            reviewTab = tabs.SelectedIndex;
            if (tabs.SelectedContent is ScrollViewer scroll) scroll.ScrollToTop();
        };
        var actions = Strings(preview.GetProperty("actions"));
        var save = new StackPanel { Margin = new(0, 4, 0, 0) };
        Grid.SetRow(save, 2);
        ReviewHost.Children.Add(save);
        ActionButton(save, "What saving will do", () => ShowSaveActions(actions)).Style = (Style)FindResource("Tertiary");
    }

    private void ShowSaveActions(string[] actions)
    {
        var dialog = new Window
        {
            Title = "Changes to be applied", Owner = this, ShowInTaskbar = false, Width = 520,
            SizeToContent = SizeToContent.Height, MaxHeight = Math.Min(ActualHeight, 440),
            ResizeMode = ResizeMode.NoResize,
            WindowStartupLocation = WindowStartupLocation.CenterOwner, FontFamily = FontFamily, FontSize = FontSize
        };
        dialog.SetResourceReference(Window.BackgroundProperty, "Paper");
        dialog.SetResourceReference(Window.ForegroundProperty, "Ink");
        var surface = new DockPanel { Margin = new(20) };
        surface.SetResourceReference(Panel.BackgroundProperty, "Paper");
        var bottom = new DockPanel { Margin = new(0, 12, 0, 0), LastChildFill = true };
        DockPanel.SetDock(bottom, Dock.Bottom);
        surface.Children.Add(bottom);
        var close = new Button { Content = "Done", Style = (Style)FindResource("Primary") };
        close.IsCancel = true;
        close.IsDefault = true;
        close.Click += (_, _) => dialog.Close();
        DockPanel.SetDock(close, Dock.Right);
        bottom.Children.Add(close);
        var feedback = Wrapped("", 13);
        feedback.VerticalAlignment = VerticalAlignment.Center;
        feedback.Margin = new(0, 0, 12, 0);
        feedback.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
        AutomationProperties.SetLiveSetting(feedback, AutomationLiveSetting.Polite);
        bottom.Children.Add(feedback);

        var writeSettings = preview.GetProperty("would_write").GetBoolean();
        var header = new StackPanel { Margin = new(0, 0, 0, 12) };
        DockPanel.SetDock(header, Dock.Top);
        surface.Children.Add(header);
        var title = Wrapped(dialog.Title, 20);
        title.FontWeight = FontWeights.SemiBold;
        header.Children.Add(title);
        AddHelper(header, writeSettings || actions.Length != 0
            ? "Saving will apply the changes below." : "There are no changes to apply.");
        var changes = new StackPanel();
        surface.Children.Add(new ScrollViewer { Content = changes, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled });
        if (writeSettings)
            SaveAction(changes, "Save AKB settings", Text(description, "config"), feedback);
        foreach (var action in actions)
        {
            var separator = action.IndexOf(": ", StringComparison.Ordinal);
            var path = separator >= 0 && IsReviewPath(action[(separator + 2)..]) ? action[(separator + 2)..] : null;
            var label = path is null ? action : action[..separator];
            if (label == "Create workspace folder") label = "Create knowledge folder";
            SaveAction(changes, label, path, feedback);
        }
        dialog.Content = surface;
        dialog.ShowDialog();
    }

    private string RouteReadiness(JsonElement route)
    {
        if (!route.GetProperty("enabled").GetBoolean()) return "Intentionally disabled";
        if (Text(route, "blocked") is { Length: > 0 } blocked) return blocked;
        var provider = Text(route, "provider");
        var model = Text(route, "model");
        if (provider == "ollama")
        {
            if (Text(discovery.GetProperty("ollama"), "state") != "models_found")
                return "Setup required. Start Ollama and install a compatible model.";
            var match = discovery.GetProperty("models").EnumerateArray()
                .FirstOrDefault(item => OllamaTag(Text(item, "id")) == OllamaTag(model));
            if (match.ValueKind == JsonValueKind.Undefined)
                return "Setup required. Install the selected model or choose an installed one.";
            if (!match.TryGetProperty("capabilities", out var reported) || Strings(reported).Length == 0)
                return "Model detected. Compatibility unverified.";
            var capability = Text(route, "operation") == "vision" ? "vision" : "completion";
            return Strings(reported).Contains(capability) ? "Ready" : "Setup required. Choose a compatible model.";
        }
        var access = discovery.GetProperty("environment").GetProperty("providers").EnumerateArray()
            .FirstOrDefault(item => Text(item, "provider") == provider);
        if (AccountModels(provider).Contains(model))
            return "Listed for this account. Processing unverified.";
        return access.ValueKind == JsonValueKind.Undefined ? "Provider unverified" : AccessStatus(Text(access, "authenticated"));
    }

    private void SaveAction(Panel host, string label, string? path, TextBlock feedback)
    {
        var row = new DockPanel { Margin = new(0, 0, 0, 8) };
        if (path is not null)
        {
            var copy = PathCopyButton(path, label, text => feedback.Text = text);
            DockPanel.SetDock(copy, Dock.Right);
            row.Children.Add(copy);
        }
        var details = new StackPanel { VerticalAlignment = VerticalAlignment.Center };
        var title = Wrapped(label);
        title.FontWeight = FontWeights.SemiBold;
        details.Children.Add(title);
        if (path is not null)
        {
            var destination = PathPreview(path);
            destination.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
            details.Children.Add(destination);
        }
        row.Children.Add(details);
        host.Children.Add(row);
    }

    private Button PathCopyButton(string path, string label, Action<string> report)
    {
        var copy = new Button { Content = "Copy", Style = (Style)FindResource("Tertiary"),
            VerticalAlignment = VerticalAlignment.Center, Margin = new(8, 0, 4, 0) };
        AutomationProperties.SetName(copy, $"Copy path for {label}");
        copy.Click += (_, _) =>
        {
            try { Clipboard.SetText(path); report("Copied path."); }
            catch (System.Runtime.InteropServices.ExternalException) { report("Clipboard unavailable. Try again."); }
        };
        return copy;
    }

    private static bool IsReviewPath(string value) => System.IO.Path.IsPathFullyQualified(value);

    private void ReviewLine(Panel host, string text)
    {
        var separator = text.IndexOf(": ", StringComparison.Ordinal);
        if (separator > 0)
        {
            var value = text[(separator + 2)..];
            ReviewRow(host, text[..separator], value, path: IsReviewPath(value));
        }
        else AddHelper(host, text);
    }

    private void PathValue(Panel host, string value, string label)
    {
        var row = new DockPanel { LastChildFill = true, Margin = new(0, 2, 0, 2) };
        var actions = new WrapPanel();
        DockPanel.SetDock(actions, Dock.Right);
        row.Children.Add(actions);
        CopyText(actions, "Copy", value);
        ((Button)actions.Children[0]).Style = (Style)FindResource("Tertiary");
        AutomationProperties.SetName(actions.Children[0], $"Copy {label}");
        row.Children.Add(PathPreview(value));
        host.Children.Add(row);
    }

    private static TextBlock PathPreview(string value)
    {
        var path = new TextBlock
        {
            Text = CompactPath(value), ToolTip = value, TextTrimming = TextTrimming.CharacterEllipsis,
            VerticalAlignment = VerticalAlignment.Center, Focusable = true, FontSize = 13
        };
        ToolTipService.SetShowsToolTipOnKeyboardFocus(path, true);
        path.SetResourceReference(TextBlock.ForegroundProperty, "Ink");
        AutomationProperties.SetName(path, value);
        return path;
    }

    private static string CompactPath(string value)
    {
        if (value.Length <= 62 || !IsReviewPath(value)) return value;
        var normalized = System.IO.Path.TrimEndingDirectorySeparator(value);
        var parent = System.IO.Path.GetDirectoryName(normalized);
        return $@"{System.IO.Path.GetPathRoot(normalized)}…\{System.IO.Path.GetFileName(parent)}\{System.IO.Path.GetFileName(normalized)}";
    }

    private void ReviewRow(Panel host, string label, string value, bool path = false, bool alignPath = false)
    {
        var row = new Grid { Margin = new(0, 2, 0, 2) };
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star), MaxWidth = 210 });
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(2, GridUnitType.Star) });
        var caption = Wrapped(label, 13);
        caption.Margin = alignPath ? new(0, 0, 12, 0) : new(0, 4, 12, 0);
        if (alignPath) caption.VerticalAlignment = VerticalAlignment.Center;
        caption.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
        row.Children.Add(caption);
        if (path && alignPath)
        {
            var aligned = new DockPanel();
            var copy = PathCopyButton(value, label, text => Status.Text = text);
            DockPanel.SetDock(copy, Dock.Right);
            aligned.Children.Add(copy);
            aligned.Children.Add(PathPreview(value));
            Grid.SetColumn(aligned, 1);
            row.Children.Add(aligned);
            host.Children.Add(row);
            return;
        }
        var cell = new StackPanel();
        Grid.SetColumn(cell, 1);
        row.Children.Add(cell);
        if (path) PathValue(cell, value, label);
        else ReadableValue(cell, value, label);
        host.Children.Add(row);
    }
}
