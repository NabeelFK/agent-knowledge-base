using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;

namespace AkbSetup;

public partial class SetupWindow
{
    // An editor can hold unfinished text without changing the last committed selection.
    private readonly HashSet<string> editingModel = [];
    private readonly Dictionary<string, string> modelProviders = [];
    private readonly Dictionary<(string Key, string Provider), string> suspendedModels = [];
    private readonly HashSet<string> aiIssues = [];
    private readonly Dictionary<(string Key, string Provider), string> customModels = [];
    private readonly Dictionary<(string Provider, string Workspace), string[]> availableApiModels = [];
    private readonly HashSet<(string Provider, string Workspace)> checkingApiModels = [];
    private readonly Dictionary<string, Action> updateModelChecks = [];
    private readonly List<(ComboBox Select, string Provider, Action Refresh)> modelSelectors = [];

    private string[] AccountModels(string provider) =>
        availableApiModels.GetValueOrDefault((provider, Current("paths.workspace")), []);

    private async Task ChangeModelProvider()
    {
        // The provider field has already changed. Keep controls laid out while
        // route resolution runs, but do not show or open the previous catalogs.
        var previous = modelSelectors.Select(entry => entry.Select).ToArray();
        foreach (var select in previous)
        {
            select.IsDropDownOpen = false;
            select.Visibility = Visibility.Hidden;
        }
        try { await Navigate(shown); }
        finally
        {
            foreach (var select in previous) select.Visibility = Visibility.Visible;
        }
    }

    private bool UsesLocalModels(string mode, JsonElement[] assignments) =>
        mode is "fully_local" or "hybrid" || Current("providers.fallback") == "local_only" ||
        assignments.Any(r => Text(r, "provider") == "ollama" && r.GetProperty("enabled").GetBoolean());

    private static bool UsesCloudModels(string mode, JsonElement[] assignments) =>
        mode is "fully_external" or "hybrid" || assignments.Any(r => Text(r, "provider") != "ollama");

    private void ClearModelEditor(string key)
    {
        editingModel.Remove(key);
        localErrors.Remove(key);
        aiIssues.Remove(key);
    }

    private bool ReconcileModels(JsonElement[] assignments)
    {
        var mode = Current("mode");
        var active = new Dictionary<string, string>();
        if (mode != "offline")
        {
            if (UsesLocalModels(mode, assignments)) active["ollama.model"] = "ollama";
            if (UsesCloudModels(mode, assignments))
            {
                var cloud = mode == "existing" ? Text(assignments[0], "automatic_provider") : Current("external");
                if (description.GetProperty("provider_model_fields").TryGetProperty(cloud, out var field))
                    active[field.GetString()!] = cloud;
            }
            foreach (var route in assignments)
                active[$"providers.{Text(route, "operation")}_model"] = Text(route, "provider");
        }

        // Task model keys are shared across providers. Never apply the old
        // provider's override to a new route. Preserve it for a switch back.
        var changed = false;
        foreach (var (key, provider) in modelProviders)
        {
            if (active.GetValueOrDefault(key) == provider) continue;
            var task = key.StartsWith("providers.") && !description.GetProperty("provider_model_fields")
                .EnumerateObject().Any(field => field.Value.GetString() == key);
            if (draft.ContainsKey(key) || task && Current(key).Length > 0)
            {
                suspendedModels[(key, provider)] = Current(key);
                if (task) Remember(key, "");
                else draft.Remove(key);
                changed = true;
            }
            ClearModelEditor(key);
        }
        foreach (var (key, provider) in active)
            if (suspendedModels.Remove((key, provider), out var value))
            {
                Remember(key, value);
                changed = true;
            }
        modelProviders.Clear();
        foreach (var pair in active) modelProviders.Add(pair.Key, pair.Value);
        return changed;
    }

    private void UpdateAiIndicator()
    {
        if (shown < 0 || shown >= sections.Length || Text(sections[shown], "id") != "intelligence") return;
        var title = Text(sections[shown], "title");
        if (Sections.ItemContainerGenerator.ContainerFromIndex(shown) is ListBoxItem item)
            item.Content = aiIssues.Count == 0 ? title : "!  " + title;
        if (aiIssues.Count == 0 && Status.Text.StartsWith($"Check {title}.", StringComparison.Ordinal))
            Status.Text = "";
    }

    private static string OllamaTag(string id) =>
        id[(id.LastIndexOf('/') + 1)..].Contains(':') ? id : id + ":latest";

    private void ModelSelector(Panel host, string label, string key, string provider, bool vision,
        string? inherited = null, bool showLabel = true, Action? onCustom = null)
    {
        var initial = Current(key);
        var choices = new List<Choice>();
        var hasEmbeddingModels = false;
        if (inherited is not null)
            choices.Add(new("", $"Use default ({ModelDisplayName(provider, inherited)})"));
        else if (provider == "claude-cli")
            choices.Add(new("", "Use Claude Code's default"));
        if (provider == "ollama")
        {
            foreach (var model in discovery.GetProperty("models").EnumerateArray())
            {
                var id = Text(model, "id");
                var capabilities = model.TryGetProperty("capabilities", out var reported) ? Strings(reported) : [];
                var savedMatch = initial.Length > 0 && OllamaTag(id) == OllamaTag(initial);
                hasEmbeddingModels |= capabilities.Contains("embedding") && !capabilities.Contains("completion");
                var compatible = capabilities.Length == 0 || (vision
                    ? capabilities.Contains("vision") : capabilities.Contains("completion"));
                if (!compatible && !savedMatch) continue;
                var suffix = capabilities.Length == 0 ? " (capabilities unverified)" :
                    capabilities.Contains("vision") ? " (text and images)" : " (text)";
                if (!compatible) suffix = capabilities.Contains("embedding")
                    ? " (saved, embeddings only)" : " (saved, incompatible with this task)";
                if (compatible || !choices.Any(choice => choice.Id == initial))
                    choices.Add(new(savedMatch ? initial : id, id + suffix));
            }
        }
        var other = new Choice("\u0001", "Custom model");
        var savedModel = provider != "ollama" && initial.Length > 0 &&
            original.TryGetValue(key, out var savedValue) && savedValue.ValueKind == JsonValueKind.String &&
            initial == savedValue.GetString();
        List<Choice> BuildChoices()
        {
            var list = new List<Choice>(choices);
            if (description.GetProperty("model_choices").TryGetProperty(provider, out var catalog))
            {
                var available = AccountModels(provider).ToHashSet();
                foreach (var item in catalog.EnumerateObject())
                {
                    var name = item.Value.GetString()!;
                    if (provider.EndsWith("-api", StringComparison.Ordinal))
                        name += available.Remove(item.Name) ? " (account)" : " (suggested)";
                    list.Add(new(item.Name, name));
                }
                foreach (var id in available.Order(StringComparer.Ordinal))
                    list.Add(new(id, id + " (account)"));
            }
            if (savedModel && !list.Any(choice => choice.Id == initial))
                list.Add(new(initial, initial + " (saved)"));
            list.Add(other);
            return list;
        }

        var options = BuildChoices();
        var recognized = options.Any(choice => choice.Id == initial);
        var select = new ComboBox
        {
            ItemsSource = options, DisplayMemberPath = nameof(Choice.Name), SelectedValuePath = nameof(Choice.Id),
            SelectedValue = recognized && !editingModel.Contains(key) ? initial : other.Id
        };
        select.SetBinding(ToolTipProperty, new System.Windows.Data.Binding("SelectedItem.Id") { Source = select });
        ToolTipService.SetShowsToolTipOnKeyboardFocus(select, true);
        if (showLabel)
        {
            var outer = host;
            var controls = new StackPanel { MaxWidth = 440, HorizontalAlignment = HorizontalAlignment.Left };
            controls.SetBinding(WidthProperty, new System.Windows.Data.Binding(nameof(ActualWidth)) { Source = outer });
            outer.Children.Add(controls);
            host = controls;
            host.Children.Add(RequiredLabel(label, select, provider.EndsWith("-api")));
        }
        AutomationProperties.SetName(select, label);
        host.Children.Add(select);
        var draftKey = (key, provider);
        var manual = new TextBox
        {
            Text = editingModel.Contains(key) || recognized
                ? customModels.GetValueOrDefault(draftKey, savedModel ? initial : "") : initial
        };
        AutomationProperties.SetName(manual, "Custom " + label);
        var manualLabel = RequiredLabel("Model name", manual, true);
        manualLabel.Margin = new(0, 6, 0, 0);
        var entry = new Grid();
        entry.Children.Add(manual);
        var example = provider == "ollama" ? "qwen3.5:4b" :
            options.FirstOrDefault(choice => choice.Id != "" && choice != other)?.Id;
        var placeholder = Wrapped(example is null ? "Enter a model ID" : $"Example: {example}", 13);
        placeholder.Margin = new(9, 0, 0, 0);
        placeholder.VerticalAlignment = VerticalAlignment.Center;
        placeholder.IsHitTestVisible = false;
        placeholder.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
        entry.Children.Add(placeholder);
        host.Children.Add(manualLabel);
        host.Children.Add(entry);
        var hint = Wrapped($"Copy the exact ID from the {provider} model list" +
            (example is null ? "." : $", e.g. {example}.") + " Availability unverified.", 13);
        host.Children.Add(hint);
        var feedback = RegisterField(key, select, host);
        if (showLabel && hasEmbeddingModels)
            AddHelper(host, "Embedding models help with search. They are excluded from the choices for writing notes.");
        if (showLabel && provider == "claude-cli")
            AddHelper(host, "Claude Code resolves aliases for your client and account. Fixed versions require client and account support.");

        void UpdateVisibility()
        {
            hint.Visibility = entry.Visibility = manualLabel.Visibility =
                Equals(select.SelectedValue, other.Id) ? Visibility.Visible : Visibility.Collapsed;
        }
        UpdateVisibility();
        placeholder.Visibility = manual.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
        void ReadSelection(bool persist = false)
        {
            if (select.SelectedItem is not Choice selected) return;
            var custom = selected == other;
            var value = custom ? manual.Text : selected.Id;
            var error = "";
            if (custom)
            {
                editingModel.Add(key);
                customModels[draftKey] = value;
                if (value.Length == 0) error = "Enter a model ID or choose one from the list.";
                else if (value.Any(char.IsWhiteSpace)) error = $"Remove spaces from the model ID. Example: {example}";
                else if (!System.Text.RegularExpressions.Regex.IsMatch(value, @"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\z"))
                    error = "Use 1 to 128 characters. Start with a letter or digit and use only letters, digits, . _ : / or -.";
            }
            else editingModel.Remove(key);

            if (error.Length == 0)
            {
                if (persist) Remember(key, value);
                localErrors.Remove(key);
                aiIssues.Remove(key);
            }
            else
            {
                localErrors[key] = error;
                aiIssues.Add(key);
            }
            SetError(feedback, error);
            UpdateAiIndicator();
        }

        // Reopening Custom can display an older cached ID. Validate as the
        // user types, but only snapshot the final active choice on a page read.
        var refreshing = false;
        void RefreshChoices()
        {
            if (select.IsDropDownOpen) return;
            var next = BuildChoices();
            if (options.SequenceEqual(next)) return;
            var selected = select.SelectedValue;
            refreshing = true;
            try
            {
                options = next;
                select.ItemsSource = next;
                select.SelectedValue = selected;
            }
            finally { refreshing = false; }
        }
        modelSelectors.Add((select, provider, RefreshChoices));
        if (provider.EndsWith("-api", StringComparison.Ordinal))
            select.DropDownClosed += (_, _) => Dispatcher.InvokeAsync(() =>
            {
                if (select.IsLoaded) RefreshChoices();
            });
        readFields.Add(() => ReadSelection(persist: true));
        select.SelectionChanged += (_, _) =>
        {
            if (refreshing) return;
            UpdateVisibility();
            ReadSelection();
            if (Equals(select.SelectedValue, other.Id))
            {
                onCustom?.Invoke();
                manual.SelectAll();
                manual.Focus();
            }
            else _ = Execute(() => Navigate(shown));
        };
        manual.TextChanged += (_, _) =>
        {
            placeholder.Visibility = manual.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
            if (Equals(select.SelectedValue, other.Id)) ReadSelection();
        };
    }

    private string ModelDisplayName(string provider, string id)
    {
        if (id.Length == 0 && provider == "claude-cli") return "Claude Code";
        return description.GetProperty("model_choices").TryGetProperty(provider, out var catalog) &&
            catalog.TryGetProperty(id, out var name) ? name.GetString()! : id;
    }
}
