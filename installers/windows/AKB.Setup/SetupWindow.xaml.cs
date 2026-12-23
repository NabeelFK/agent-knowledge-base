using System.IO;
using System.Diagnostics;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using Microsoft.Win32;

namespace AkbSetup;

public partial class SetupWindow : Window
{
    private readonly string python;
    private string config;
    private SetupClient? client;
    private JsonElement description;
    private JsonElement[] sections = [];
    private readonly Dictionary<string, JsonElement> original = [];
    private readonly Dictionary<string, object?> draft = [];
    private readonly List<Action> readFields = [];
    private readonly Dictionary<string, (Control Input, TextBlock Error)> fieldControls = [];
    private readonly Dictionary<string, string> invalidText = [];
    private readonly Dictionary<string, string> localErrors = [];
    private int reviewTab;
    private bool editingReview;
    private JsonElement preview;
    private JsonElement discovery;
    private JsonElement embeddings;
    private JsonElement mediaCandidates;
    private string? discoveryInputs;
    private JsonElement locations;
    private JsonElement[] routes = [];
    private readonly HashSet<string> openDetails = [];
    private int shown = -1;
    private bool navigating;
    private bool busy;
    private bool saved;

    internal SetupWindow(string python, string config)
    {
        InitializeComponent();
        this.python = python;
        this.config = config;
        Loaded += async (_, _) =>
        {
            await Execute(LoadSetup);
            await LookForUpdate();
        };
        Closed += (_, _) => client?.Dispose();
        Closing += (_, e) => e.Cancel = busy;
    }

    private async Task LookForUpdate()
    {
        // The updates.* settings and the cached answer decide whether GitHub is asked at all.
        try
        {
            await UpdateWindow.CallAsync(python, config, "resume");
            var state = await UpdateWindow.CallAsync(python, config, "check", "--automatic");
            if (state.TryGetProperty("update_available", out var found) && found.GetBoolean())
                Updates.Content = $"AKB {Text(state, "latest")} is available…";
        }
        catch (Exception error) when (error is IOException or JsonException or System.ComponentModel.Win32Exception) { }
    }

    private void UpdatesClicked(object sender, RoutedEventArgs e) =>
        new UpdateWindow(python, config) { Owner = this }.ShowDialog();

    private async Task Execute(Func<Task> work)
    {
        if (busy) return;
        busy = true;
        Working.Visibility = Visibility.Visible;
        Page.IsEnabled = ReviewHost.IsEnabled = false;
        Next.IsEnabled = Sections.IsEnabled = OpenConfig.IsEnabled = Cancel.IsEnabled = Back.IsEnabled = false;
        Status.Text = "";
        try { await work(); }
        catch (SetupRequestException error) { Status.Text = RequestFeedback(error); }
        catch (InvalidOperationException error) { Status.Text = error.Message; }
        catch (TimeoutException)
        {
            client?.Dispose();
            client = null;
            Status.Text = "AKB took too long to respond. Close and reopen Setup.";
        }
        catch (Exception error) when (error is IOException or JsonException or System.ComponentModel.Win32Exception)
        {
            Status.Text = "AKB could not open the configuration. Check the selected file and try again.";
        }
        finally
        {
            busy = false;
            Working.Visibility = Visibility.Collapsed;
            Page.IsEnabled = ReviewHost.IsEnabled = true;
            Next.IsEnabled = Sections.IsEnabled = client is not null;
            Cancel.IsEnabled = true;
            Back.IsEnabled = !saved && shown > 0;
            OpenConfig.IsEnabled = true;
        }
    }

    private async Task LoadSetup()
    {
        client?.Dispose();
        client = new SetupClient(python, config);
        description = await client.CallAsync("describe");
        sections = description.GetProperty("sections").EnumerateArray().ToArray();
        original.Clear();
        foreach (var item in description.GetProperty("values").EnumerateObject())
            original[item.Name] = item.Value;
        draft.Clear();
        invalidText.Clear();
        localErrors.Clear();
        editingReview = false;
        customModels.Clear();
        availableApiModels.Clear();
        checkingApiModels.Clear();
        editingModel.Clear();
        suspendedModels.Clear();
        modelProviders.Clear();
        aiIssues.Clear();
        reviewTab = 0;
        discovery = default;
        embeddings = mediaCandidates = default;
        discoveryInputs = null;
        locations = default;
        routes = [];
        openDetails.Clear();
        SetupKind.Text = description.GetProperty("existing").GetBoolean()
            ? "Edit an existing configuration" : "Set up your knowledge base";
        saved = false;
        Sidebar.Width = new GridLength(176);
        Sections.Visibility = Next.Visibility = Back.Visibility = Visibility.Visible;
        shown = -1;
        readFields.Clear();
        navigating = true;
        Sections.Items.Clear();
        foreach (var section in sections)
            Sections.Items.Add(Text(section, "title"));
        Sections.Items.Add("Review");
        navigating = false;
        await Navigate(0);
    }

    private async Task Navigate(int index)
    {
        foreach (var read in readFields) read();
        var offset = index == shown ? PageScroll.VerticalOffset : 0;
        if (index == sections.Length)
        {
            if (!await ValidatePage(null)) return;
            var changes = new Dictionary<string, object?>(draft);
            if (!description.GetProperty("existing").GetBoolean() && !changes.ContainsKey("mode"))
                changes["mode"] = "offline";
            await LoadDiscovery();
            preview = await client!.CallAsync("preview", ("draft", changes));
            editingReview = false;
        }
        else
        {
            var id = Text(sections[index], "id");
            if (id == "relevance" && Value("search.semantic").ValueKind == JsonValueKind.True)
                await FindEmbeddings();
            if (id is "paths" or "capture" or "storage")
                locations = await client!.CallAsync("locations", ("draft", draft));
            if (id is "models" or "storage" or "permissions" ||
                id == "intelligence" && Current("mode") != "offline")
                await LoadDiscovery();
            if (id == "models")
                mediaCandidates = await client!.CallAsync("media_candidates", ("draft", MediaInputs()));
            if (id == "intelligence")
            {
                async Task<JsonElement[]> ReadRoutes() =>
                    (await client!.CallAsync("routes", ("draft", draft))).EnumerateArray().ToArray();
                routes = Current("mode") == "offline" ? [] : await ReadRoutes();
                if (ReconcileModels(routes) && routes.Length > 0) routes = await ReadRoutes();
            }
        }
        navigating = true;
        shown = index;
        Sections.SelectedIndex = index;
        Sections.ScrollIntoView(Sections.SelectedItem);
        navigating = false;
        Render();
        UpdateAiIndicator();
        PageScroll.ScrollToVerticalOffset(offset);
    }

    private async Task<bool> ValidatePage(string? section)
    {
        var issues = (await client!.CallAsync("validate", ("draft", draft), ("section", section), ("prerequisites", true)))
            .EnumerateObject().ToDictionary(p => p.Name, p => p.Value.GetString()!);
        foreach (var (key, error) in localErrors)
            if (section is null || fieldControls.ContainsKey(key))
            {
                if (Current("mode") == "offline" &&
                    (key.StartsWith("providers.", StringComparison.Ordinal) || key.StartsWith("ollama.", StringComparison.Ordinal)))
                    continue;
                if (key == "providers.unattended_max_requests_per_day" &&
                    (Current("mode") is "offline" or "fully_local" ||
                     Value("providers.allow_unattended_external").ValueKind == JsonValueKind.False))
                    continue;
                issues[key] = error;
            }
        foreach (var (key, field) in fieldControls)
            SetError(field.Error, issues.GetValueOrDefault(key, ""));
        var attention = new List<string>();
        for (int i = 0; i < sections.Length; i++)
        {
            var title = Text(sections[i], "title");
            var invalidKeys = sections[i].GetProperty("fields").EnumerateArray()
                .Select(field => Text(field, "key")).Where(issues.ContainsKey).ToArray();
            var invalid = invalidKeys.Length > 0;
            if (Text(sections[i], "id") == "intelligence" && section is null or "intelligence")
            {
                aiIssues.Clear();
                aiIssues.UnionWith(invalidKeys);
            }
            if (invalid) attention.Add(title);
            if (invalid || section is null || Text(sections[i], "id") == section)
            {
                var item = Sections.ItemContainerGenerator.ContainerFromIndex(i) as ListBoxItem;
                if (item != null) item.Content = invalid ? "!  " + title : title;
            }
        }
        if (issues.Count == 0) return true;

        var first = issues.First();
        var index = Array.FindIndex(sections, s => s.GetProperty("fields").EnumerateArray()
            .Any(f => Text(f, "key") == first.Key));
        if (index >= 0 && index != shown) await Navigate(index);
        if (fieldControls.TryGetValue(first.Key, out var target))
        {
            SetError(target.Error, first.Value);
            for (var parent = target.Input.Parent; parent is FrameworkElement element; parent = element.Parent)
                if (element is Expander expander) expander.IsExpanded = true;
            _ = Dispatcher.BeginInvoke(() =>
            {
                target.Input.BringIntoView();
                target.Input.Focus();
            });
        }
        Status.Text = index < 0 ? first.Value : $"Check {string.Join(", ", attention)}. {first.Value}";
        return false;
    }

    private TextBlock RegisterField(string key, Control input, Panel host)
    {
        var error = InlineFeedback(host);
        fieldControls[key] = (input, error);
        if (localErrors.TryGetValue(key, out var message)) SetError(error, message);
        return error;
    }

    private static string Text(JsonElement element, string property) =>
        element.GetProperty(property).GetString() ?? "";

    private void AddText(string value, bool title = false)
    {
        Page.Children.Add(new TextBlock
        {
            Text = value, TextWrapping = TextWrapping.Wrap, Margin = new Thickness(0, 0, 0, title ? 16 : 8),
            FontSize = title ? 22 : 14,
            FontWeight = title ? FontWeights.SemiBold : FontWeights.Normal,
        });
    }

    private void Render()
    {
        modelSelectors.Clear();
        updateModelChecks.Clear();
        Page.Children.Clear();
        ReviewHost.Children.Clear();
        ReviewHost.Visibility = shown == sections.Length ? Visibility.Visible : Visibility.Collapsed;
        PageScroll.Visibility = shown == sections.Length ? Visibility.Collapsed : Visibility.Visible;
        readFields.Clear();
        fieldControls.Clear();
        PageScroll.ScrollToTop();
        Progress.Text = shown == sections.Length ? "" : $"{shown + 1} of {sections.Length}";
        Next.Content = shown == sections.Length ? "Save settings" :
            editingReview ? "Return to review" : "Continue";
        Cancel.Content = "Cancel";
        Cancel.ClearValue(StyleProperty);
        if (shown == sections.Length)
        {
            AddReview();
            return;
        }
        BuildPage(sections[shown]);
    }

    private static string Human(JsonElement value) => value.ValueKind switch
    {
        JsonValueKind.Null => "Default",
        JsonValueKind.True => "On",
        JsonValueKind.False => "Off",
        JsonValueKind.Array => string.Join(", ", value.EnumerateArray().Select(Human)),
        _ => value.ToString()
    };

    private void Remember(string key, object? value)
    {
        var current = JsonSerializer.SerializeToElement(value);
        if (original.TryGetValue(key, out var start) &&
            (current.GetRawText() == start.GetRawText() ||
             current.ValueKind == JsonValueKind.String && current.GetString() == "" &&
             start.ValueKind == JsonValueKind.Null))
            draft.Remove(key);
        else
            draft[key] = value;
    }

    private JsonElement Value(string key) => draft.TryGetValue(key, out var picked)
        ? JsonSerializer.SerializeToElement(picked)
        : original[key];

    private void AddField(JsonElement field, Panel? host = null)
    {
        var key = Text(field, "key");
        var label = Text(field, "label");
        var kind = Text(field, "kind");
        var required = kind == "number" || key is "paths.workspace" or "ollama.endpoint" or "search.embedding_model" ||
            key == "agent_project" && Strings(Value("agent_clients")).Length > 0 ||
            key == "whisper.sha256" && Current("whisper.model").Length > 0 && Path.GetFileName(Current("whisper.model")) != "ggml-small.en.bin" ||
            key.StartsWith("tools.") && (Value("media.automatic_download").ValueKind == JsonValueKind.True ||
                key != "tools.yt_dlp" && (Value("ocr.enabled").ValueKind == JsonValueKind.True || Current("whisper.model").Length > 0)) ||
            key == "ocr.python" && !discovery.GetProperty("environment").GetProperty("ocr").GetProperty("paddle_available").GetBoolean() ||
            (key is "ocr.detection_dir" or "ocr.recognition_dir") && !discovery.GetProperty("environment").GetProperty("ocr").GetProperty("models_available").GetBoolean() ||
            key == "paths.vault" && Current("vault_mode") == "existing";
        if (key is "capture.directory" or "telegram.user_id")
            label += " (optional)";
        var value = Value(key);
        var current = value.ValueKind == JsonValueKind.Null ? "" : value.ToString();
        if (key == "paths.vault" && current.Length == 0 && Current("vault_mode") == "create")
            current = Text(description, "default_vault");
        var row = new StackPanel { Margin = new Thickness(0, 8, 0, 0) };
        (host ?? Page).Children.Add(row);
        Control target;
        if (kind == "bool")
        {
            var check = new CheckBox { Content = label, IsChecked = value.ValueKind == JsonValueKind.True };
            target = check;
            row.Children.Add(check);
            readFields.Add(() => Remember(key, check.IsChecked == true));
            if (key is "search.semantic" or "ocr.enabled")
            {
                // Run after the visible children have collected their final values.
                check.Unchecked += (_, _) => readFields.Add(() =>
                {
                    var hidden = key == "search.semantic"
                        ? new[] { "search.embedding_model", "search.gpu", "search.dimensions" }
                        : new[] { "ocr.device", "ocr.python", "ocr.detection_dir", "ocr.recognition_dir" };
                    foreach (var child in hidden)
                    {
                        draft.Remove(child);
                        localErrors.Remove(child);
                        invalidText.Remove(child);
                    }
                });
            }
            if (key is "search.semantic" or "ocr.enabled" or "telegram.enabled" or "providers.allow_unattended_external" or "providers.allow_external_images" or "providers.allow_external_reassessment" or "intelligence.vision")
                check.Click += async (_, _) => await Execute(() => Navigate(shown));
        }
        else if (kind == "choice")
        {
            var choices = field.GetProperty("choices").EnumerateArray()
                .Select(c => new Choice(c[0].GetString()!, c[1].GetString()!)).ToList();
            if (choices.All(c => c.Id != current))
                choices.Add(new Choice(current, current));
            var select = new ComboBox { ItemsSource = choices, DisplayMemberPath = nameof(Choice.Name),
                SelectedValuePath = nameof(Choice.Id), SelectedValue = current, MinHeight = 30 };
            target = select;
            row.Children.Add(RequiredLabel(label, select, required));
            row.Children.Add(select);
            readFields.Add(() => Remember(key, select.SelectedValue?.ToString() ?? current));
            if (key is "mode" or "external")
                select.SelectionChanged += async (_, _) => await Execute(ChangeModelProvider);
            else if (key is "vault_mode" or "ocr.device" or "agent_scope")
                select.SelectionChanged += async (_, _) => await Execute(() => Navigate(shown));
        }
        else if (kind is "topics" or "multichoice")
        {
            AddSelections(row, field, value);
            return;
        }
        else if (kind == "retention")
        {
            AddRetention(row, key, current);
            return;
        }
        else
        {
            var input = new TextBox
            {
                Text = invalidText.GetValueOrDefault(key, current),
                MaxWidth = kind == "number" ? 144 : 620,
                HorizontalAlignment = HorizontalAlignment.Left,
                MinWidth = kind == "number" ? 112 : 220
            };
            if (kind is "folder" or "file") input.HorizontalAlignment = HorizontalAlignment.Stretch;
            target = input;
            row.Children.Add(RequiredLabel(label, input, required));
            var entry = new DockPanel();
            if (kind is "folder" or "file")
            {
                entry.MaxWidth = 660;
                entry.HorizontalAlignment = HorizontalAlignment.Left;
                entry.SetBinding(WidthProperty, new System.Windows.Data.Binding(nameof(ActualWidth)) { Source = row });
                input.MaxWidth = double.PositiveInfinity;
                input.SetBinding(ToolTipProperty, new System.Windows.Data.Binding(nameof(TextBox.Text)) { Source = input });
                var browse = new Button { Content = "Browse…", Margin = new Thickness(8, 0, 0, 0) };
                AutomationProperties.SetName(browse, $"Browse for {label}");
                browse.Click += (_, _) =>
                {
                    if (kind == "folder")
                    {
                        var dialog = new OpenFolderDialog { Title = label };
                        if (dialog.ShowDialog(this) == true) input.Text = dialog.FolderName;
                    }
                    else
                    {
                        var dialog = new OpenFileDialog { Title = label };
                        if (dialog.ShowDialog(this) == true) input.Text = dialog.FileName;
                    }
                };
                DockPanel.SetDock(browse, Dock.Right);
                entry.Children.Add(browse);
            }
            entry.Children.Add(input);
            row.Children.Add(entry);
            readFields.Add(() =>
            {
                if (kind == "number")
                {
                    if (!int.TryParse(input.Text, out var number) || number < 0)
                    {
                        invalidText[key] = input.Text;
                        localErrors[key] = "Enter a whole number of zero or more.";
                        return;
                    }
                    invalidText.Remove(key);
                    localErrors.Remove(key);
                    Remember(key, number);
                }
                else Remember(key, input.Text.Trim());
            });
        }
        AutomationProperties.SetName(target, required ? $"{label}, required" : label);
        RegisterField(key, target, row);
        var help = Text(field, "help");
        if (help.Length > 0 && key is not ("telegram.enabled" or "capture.directory" or "search.semantic"))
            AddHelper(row, help);
    }

    private async Task LoadDiscovery(bool force = false)
    {
        var inputs = draft.Where(entry => entry.Key is "mode" or "external" or "paths.workspace"
                or "intelligence.vision" || entry.Key.StartsWith("tools.") ||
                entry.Key.StartsWith("ocr.") || entry.Key.StartsWith("whisper.") ||
                entry.Key.StartsWith("ollama.") || entry.Key.StartsWith("providers."))
            .OrderBy(entry => entry.Key).ToDictionary(entry => entry.Key, entry => entry.Value);
        // Detection returns access for all services. Cloud model and service
        // choices affect routing, not hardware, credentials or installed tools.
        var serialized = JsonSerializer.Serialize(inputs.Where(pair =>
            pair.Key != "external" && !(pair.Key.StartsWith("providers.") && pair.Key.EndsWith("_model")))
            .ToDictionary(pair => pair.Key, pair => pair.Value));
        if (!force && discoveryInputs == serialized) return;
        var invalid = await client!.CallAsync("validate", ("draft", inputs));
        foreach (var issue in invalid.EnumerateObject()) inputs.Remove(issue.Name);
        var detected = await client!.CallAsync("discover", ("draft", inputs));
        if (discovery.ValueKind != JsonValueKind.Undefined && Text(discovery, "workspace") != Text(detected, "workspace"))
            availableApiModels.Clear();
        discovery = detected;
        discoveryInputs = serialized;
    }

    private void Finish(JsonElement result)
    {
        saved = true;
        ReviewHost.Visibility = Visibility.Collapsed;
        PageScroll.Visibility = Visibility.Visible;
        Page.Children.Clear();
        PageScroll.ScrollToTop();
        var heading = Wrapped("AKB setup complete", 23);
        heading.FontWeight = FontWeights.SemiBold;
        Page.Children.Add(heading);
        AddHelper(Page, "Your settings are saved.");
        Cancel.Content = "Finish setup";
        Cancel.Style = (Style)FindResource("Primary");
        Sidebar.Width = new GridLength(0);
        Sections.Visibility = Visibility.Collapsed;
        Next.Visibility = Back.Visibility = Visibility.Collapsed;
        Progress.Text = "";
        var workspace = result.TryGetProperty("workspace", out var folder) ? folder.GetString()! : Current("paths.workspace");
        var pending = Strings(result.GetProperty("pending_actions"));
        if (pending.Length != 0)
        {
            var attention = Card(Page, "Needs attention");
            foreach (var action in pending)
                AddHelper(attention, result.GetProperty("action_errors").TryGetProperty(action, out var detail)
                    ? $"{action}. {detail.GetString()}" : $"{action}. Reopen the relevant settings to retry.");
        }

        if (result.GetProperty("semantic_enabled").GetBoolean())
        {
            var search = Card(Page, "Search index");
            AddHelper(search, "Semantic search finds notes by meaning, even when the words differ.\n" +
                "Build the index after adding knowledge notes or changing your embedding settings.");
            ActionButton(search, "Build search index", () => _ = Execute(async () =>
            {
                Status.Text = "Indexing existing notes locally…";
                var code = await RunChild(python, ["-m", "akb", "--config", config, "index", "embed"]);
                Status.Text = code == 0 ? "Search index updated." :
                    "Could not finish indexing. Add processed notes, check Ollama and retry. Word search remains available.";
            }));
        }
        var ready = Card(Page, "Next steps");
        var launch = new WrapPanel();
        ready.Children.Add(launch);
        ActionButton(launch, "Import saved videos", () =>
            new ImportWindow(python, config) { Owner = this }.ShowDialog());
        ActionButton(launch, "Open AKB Tray", () => _ = Execute(() =>
        {
            LaunchTray();
            Status.Text = "Look for the AKB icon in the system tray.";
            return Task.CompletedTask;
        }));
        if (Directory.Exists(workspace))
            ActionButton(launch, "Open knowledge folder", () => _ = Execute(() =>
            {
                Process.Start(new ProcessStartInfo(workspace) { UseShellExecute = true })?.Dispose();
                return Task.CompletedTask;
            }));
        if (result.TryGetProperty("processing_later", out var later) && later.GetBoolean())
            AddHelper(ready, "AI setup deferred. AKB can use local defaults if you start processing and Ollama is available.");

        var storage = Card(Page, "Workspace");
        ReviewRow(storage, "Knowledge folder", workspace, path: true, alignPath: true);
        if (result.TryGetProperty("vault", out var vault) && vault.GetString() is { Length: > 0 } vaultPath)
            ReviewRow(storage, "Obsidian vault", vaultPath, path: true, alignPath: true);

        var projects = result.TryGetProperty("connected_projects", out var connected) ? Strings(connected) : [];
        var api = result.GetProperty("api_providers");
        var telegram = result.GetProperty("telegram_enabled").GetBoolean();
        var desktopCapture = result.GetProperty("capture_enabled").GetBoolean();
        if (projects.Length != 0 || api.GetArrayLength() > 0 || telegram || desktopCapture)
        {
            var connections = Card(Page, "Connections");
            foreach (var name in projects)
                ReviewRow(connections, name, "Registered in client settings");
            if (api.GetArrayLength() > 0)
                Details(connections, "Manage cloud API keys", area => AddCredentials(api, area));
            if (telegram)
                ActionButton(connections, "Set up Telegram pairing", () => AddTelegram(Text(result, "telegram_owner"), () => Finish(result)));
            if (desktopCapture) AddCaptureCheck(connections);
        }
        var executable = python.Replace("'", "''");
        var configPath = config.Replace("'", "''");
        Details(Page, "Command-line tools", next =>
            CopyText(next, "Copy note command",
                $"& '{executable}' -m akb --config '{configPath}' add --title 'My first note' --text 'Something worth keeping'"),
            align: true);

        void AddCaptureCheck(Panel connections)
        {
            AddHelper(connections, "Use Send to AKB in your browser to test desktop capture.");
            ActionButton(connections, "Check capture folder", () => _ = Execute(async () =>
            {
                var check = await client!.CallAsync("capture_check");
                Status.Text = check.GetProperty("accepted").GetInt32() > 0
                    ? "Ready to collect. Open the tray to start the monitor, or run akb capture scan."
                    : "No new valid captures found. Check the folder shown in the extension’s Options.";
            }));
        }
    }

    private void AddCredentials(JsonElement available, Panel host)
    {
        var credentialCard = Card(host);
        AddHelper(credentialCard, "Save a key for this workspace when you use a cloud API. Windows Credential Manager makes it available after you sign in again.");
        var choices = available.EnumerateArray()
            .Select(p => new Choice(p[0].GetString()!, p[1].GetString()!)).ToArray();
        var provider = new ComboBox { ItemsSource = choices, DisplayMemberPath = nameof(Choice.Name), SelectedIndex = 0,
            Width = 348, HorizontalAlignment = HorizontalAlignment.Left };
        AutomationProperties.SetName(provider, "Cloud API provider");
        credentialCard.Children.Add(new Label { Content = "Provider", Target = provider });
        credentialCard.Children.Add(provider);
        var password = new PasswordBox { Margin = new Thickness(0, 4, 0, 8), Width = 348,
            HorizontalAlignment = HorizontalAlignment.Left };
        AutomationProperties.SetName(password, "API key");
        credentialCard.Children.Add(RequiredLabel("API key", password, true));
        credentialCard.Children.Add(password);
        var buttons = new StackPanel { Orientation = Orientation.Horizontal };
        var save = new Button { Content = "Save API key" };
        var remove = new Button { Content = "Remove saved key" };
        save.Click += async (_, _) => await Execute(async () =>
        {
            var key = password.Password;
            password.Clear();
            if (key.Length == 0) throw new InvalidOperationException("Enter the API key from your provider.");
            if (provider.SelectedItem is not Choice selected) return;
            await client!.CallAsync("save_key", ("provider", selected.Id), ("key", key));
            Status.Text = "API key saved.";
        });
        remove.Click += async (_, _) => await Execute(async () =>
        {
            if (provider.SelectedItem is not Choice selected) return;
            if (MessageBox.Show(this, $"Remove the saved key for {selected.Name} from this workspace?",
                "Remove saved key", MessageBoxButton.YesNo, MessageBoxImage.Question) != MessageBoxResult.Yes)
                return;
            await client!.CallAsync("remove_key", ("provider", selected.Id));
            Status.Text = "Saved key removed.";
        });
        buttons.Children.Add(save);
        buttons.Children.Add(remove);
        credentialCard.Children.Add(buttons);
    }

    private void CompleteSave(JsonElement result, Action launchTray)
    {
        Finish(result);
        if (result.GetProperty("initial_setup").GetBoolean())
            launchTray();
    }

    private void LaunchTray()
    {
        var tray = Path.Combine(Path.GetDirectoryName(python)!, "pythonw.exe");
        var start = new ProcessStartInfo(tray) { UseShellExecute = false, CreateNoWindow = true };
        foreach (var argument in new[] { "-m", "akb", "--config", config, "tray" })
            start.ArgumentList.Add(argument);
        Process.Start(start)?.Dispose();
    }

    private async void NextClicked(object sender, RoutedEventArgs e) => await Execute(async () =>
    {
        if (shown == sections.Length)
        {
            CompleteSave(await client!.CallAsync("apply"), LaunchTray);
        }
        else
        {
            foreach (var read in readFields) read();
            if (await ValidatePage(Text(sections[shown], "id")))
                await Navigate(editingReview ? sections.Length : shown + 1);
        }
    });

    private async void BackClicked(object sender, RoutedEventArgs e) =>
        await Execute(() => Navigate(Math.Max(0, shown - 1)));

    private async void SectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (navigating || busy || Sections.SelectedIndex < 0 || Sections.SelectedIndex == shown) return;
        var index = Sections.SelectedIndex;
        navigating = true;
        Sections.SelectedIndex = shown;
        navigating = false;
        await Execute(() => Navigate(index));
    }

    private async void OpenClicked(object sender, RoutedEventArgs e)
    {
        var picker = new OpenFileDialog { Filter = "AKB configuration (*.toml)|*.toml", CheckFileExists = true };
        if (picker.ShowDialog(this) != true) return;
        config = picker.FileName;
        await Execute(LoadSetup);
    }

    private void CancelClicked(object sender, RoutedEventArgs e) => Close();

    private sealed record Choice(string Id, string Name);
}
