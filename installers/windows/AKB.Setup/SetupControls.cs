using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;

namespace AkbSetup;

public partial class SetupWindow
{
    private static TextBlock InlineFeedback(Panel host)
    {
        var feedback = Wrapped("", 13);
        feedback.Visibility = Visibility.Collapsed;
        feedback.Margin = new(0, 4, 0, 4);
        AutomationProperties.SetLiveSetting(feedback, AutomationLiveSetting.Polite);
        host.Children.Add(feedback);
        return feedback;
    }

    private static void SetError(TextBlock feedback, string message)
    {
        feedback.SetResourceReference(TextBlock.ForegroundProperty, "ErrorInk");
        feedback.Text = message;
        feedback.Visibility = message.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
    }

    private static string RequestFeedback(SetupRequestException error) => error.Code switch
    {
        "telegram_discovery_required" => "Go back and find your account again before saving recovery.",
        "telegram_passphrase_weak" => "Use a recovery passphrase of at least 12 characters.",
        "telegram_rate_limited" => "Telegram requested a pause. Try again later.",
        "telegram_token_invalid" or "telegram_unauthorized" => "Check the bot token in BotFather.",
        _ => error.Action switch
        {
            "telegram_recovery" => "Recovery setup could not finish. Check the file location and try again.",
            "telegram_identify" => "Could not check the bot. Check its token, connection and private test message.",
            "telegram_pair" => "Could not pair the bot. Check the token and complete recovery setup.",
            "telegram_test" => "Could not collect a test message. Check pairing and pause any running monitor.",
            "apply" => "Settings could not be saved. Check the configuration folder and review your changes again.",
            "discover" => "Could not finish checking tools. Verify your selected locations and retry.",
            "available_models" => "Could not check available models. Check the API key and try again.",
            "capture_check" => "Could not check the capture folder. Check that AKB can read it.",
            "save_key" or "remove_key" => "Windows could not update the saved key. Check Credential Manager and try again.",
            "routes" => "Cannot preview task assignments. Check model IDs and provider permissions.",
            "preview" => "Review could not load. Check the workspace and task assignments. Your edits are still here.",
            "locations" => "Cannot inspect the workspace. Choose a readable local folder.",
            _ => $"Setup could not finish {error.Action.Replace('_', ' ')} ({error.Code}). Your edits are still here."
        }
    };

    private static Label RequiredLabel(string label, Control target, bool required) =>
        new() { Content = required ? RequiredText(label) : label, Target = target,
            Padding = new(0, 0, 0, 4) };

    private static TextBlock RequiredText(string label)
    {
        var caption = Wrapped("");
        caption.Inlines.Add(new System.Windows.Documents.Run(label));
        var mark = new System.Windows.Documents.Run(" *");
        mark.SetResourceReference(System.Windows.Documents.Run.ForegroundProperty, "ErrorInk");
        caption.Inlines.Add(mark);
        AutomationProperties.SetName(caption, $"{label}, required");
        return caption;
    }

    private static TextBox ReadableValue(Panel host, string value, string name, bool wrapped = true)
    {
        var input = new TextBox
        {
            Text = value, IsReadOnly = true, TextWrapping = wrapped ? TextWrapping.Wrap : TextWrapping.NoWrap,
            BorderThickness = new(0), Padding = new(0, 4, 0, 4), MinHeight = 0,
            Background = System.Windows.Media.Brushes.Transparent, ToolTip = value.Length > 62 ? value : null
        };
        AutomationProperties.SetName(input, name);
        host.Children.Add(input);
        return input;
    }

    private void AddSelections(Panel host, JsonElement field, JsonElement value)
    {
        var key = Text(field, "key");
        if (Text(field, "kind") == "topics")
        {
            AddTopics(host, key, value);
            return;
        }
        if (key == "agent_grants")
        {
            AddPermissions(host, field);
            return;
        }

        var detected = discovery.GetProperty("environment").GetProperty("agent_clients").EnumerateArray()
            .ToDictionary(item => Text(item, "client"), item => item.GetProperty("detected").GetBoolean());
        var selected = Strings(value).ToHashSet();
        var clients = new List<(string Id, CheckBox Box)>();
        foreach (var item in field.GetProperty("choices").EnumerateArray())
        {
            var id = item[0].GetString()!;
            var name = item[1].GetString()!;
            var row = new DockPanel { Margin = new(0, 4, 0, 0) };
            var status = Wrapped(detected.GetValueOrDefault(id) ? "App detected" : "App not detected", 13);
            status.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
            status.VerticalAlignment = VerticalAlignment.Center;
            DockPanel.SetDock(status, Dock.Right);
            row.Children.Add(status);
            var check = new CheckBox { Content = name, IsChecked = selected.Contains(id) };
            AutomationProperties.SetHelpText(check, status.Text);
            row.Children.Add(check);
            host.Children.Add(row);
            clients.Add((id, check));
        }
        readFields.Add(() => Remember(key, clients.Where(c => c.Box.IsChecked == true).Select(c => c.Id).ToArray()));
    }

    private string TopicLabel(string value)
    {
        foreach (var group in description.GetProperty("topic_groups").EnumerateArray())
            foreach (var pair in group[1].EnumerateArray())
                if (string.Equals(pair[0].GetString(), value, StringComparison.OrdinalIgnoreCase))
                    return pair[1].GetString()!;
        return value switch
        {
            "ai" => "AI",
            "technical 3D and Blender workflows" => "Technical 3D and Blender workflows",
            "" => "",
            _ => char.ToUpperInvariant(value[0]) + value[1..]
        };
    }

    private static string[] Strings(JsonElement value) => value.ValueKind == JsonValueKind.Array
        ? value.EnumerateArray().Select(item => item.GetString()!).ToArray() : [];

    private void AddTopics(Panel host, string key, JsonElement value)
    {
        var interests = key == "intelligence.scope";
        var selected = Strings(value).ToList();
        var limits = description.GetProperty("topic_limits");
        var maximum = limits.GetProperty("max_items").GetInt32();
        var minimum = limits.GetProperty("min_items").GetInt32();
        var maxLength = limits.GetProperty("max_item_length").GetInt32();
        var defaults = Strings(description.GetProperty("topic_defaults").GetProperty(key));
        var suggestions = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var boxes = new List<(string Id, CheckBox Box)>();
        var updating = false;
        var toolbar = new WrapPanel();
        host.Children.Add(toolbar);
        var count = RequiredText("");
        count.Margin = new(0, 4, 12, 0);
        count.VerticalAlignment = VerticalAlignment.Center;
        toolbar.Children.Add(count);

        var groups = new WrapPanel { Margin = new(0, 8, 0, 0) };
        host.Children.Add(groups);
        var included = new StackPanel();
        host.Children.Add(included);
        var entry = new DockPanel { MaxWidth = 520, HorizontalAlignment = HorizontalAlignment.Left };
        var add = new Button { Content = "Add", Margin = new(8, 0, 0, 0) };
        DockPanel.SetDock(add, Dock.Right);
        entry.Children.Add(add);
        var input = new TextBox();
        AutomationProperties.SetName(input, interests ? "New interest" : "New category");
        var inputLayer = new Grid();
        inputLayer.Children.Add(input);
        var placeholder = Wrapped(interests ? "Example: bird photography" : "Example: reference");
        placeholder.IsHitTestVisible = false;
        placeholder.Margin = new(9, 0, 0, 0);
        placeholder.VerticalAlignment = VerticalAlignment.Center;
        placeholder.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
        inputLayer.Children.Add(placeholder);
        entry.Children.Add(inputLayer);
        var custom = Card(host, interests ? "Your additions" : "Custom categories");
        entry.SetBinding(WidthProperty, new System.Windows.Data.Binding(nameof(ActualWidth)) { Source = custom });
        var tags = new WrapPanel { Margin = new(0, 0, 0, 4) };
        custom.Children.Add(tags);
        custom.Children.Add(new Label { Content = interests ? "Add an interest" : "Add a category", Target = input });
        custom.Children.Add(entry);
        AddHelper(custom, $"Up to {maxLength} characters per entry.");
        var error = RegisterField(key, input, custom);
        var fieldError = InlineFeedback(host);

        bool Includes(string id) => selected.Contains(id, StringComparer.OrdinalIgnoreCase);
        void Refresh()
        {
            ((System.Windows.Documents.Run)count.Inlines.FirstInline).Text = $"{selected.Count} of {maximum} selected";
            AutomationProperties.SetName(count, $"{count.Text}. Select at least {minimum}.");
            updating = true;
            foreach (var (id, box) in boxes) box.IsChecked = Includes(id);
            updating = false;
            tags.Children.Clear();
            foreach (var item in selected.Where(s => !suggestions.Contains(s)))
            {
                var chip = ActionButton(tags, $"{item}  ×", () =>
                {
                    selected.Remove(item);
                    SetError(error, "");
                    Refresh();
                });
                chip.Content = Wrapped($"{item}  ×", 13);
                chip.MaxWidth = 300;
                AutomationProperties.SetName(chip, $"Remove {item}");
            }
            var message = selected.Count < minimum ? "Select or add at least one entry." : "";
            SetError(fieldError, message);
            if (message.Length == 0) localErrors.Remove(key);
            else localErrors[key] = message;
        }

        void AddGroup(string title, IEnumerable<(string Id, string Label)> options, bool fullWidth = false)
        {
            var available = options.ToArray();
            if (available.Length == 0) return;
            var area = new StackPanel { Margin = new(0, 0, 12, 8) };
            var heading = Wrapped(title, 14);
            heading.FontWeight = FontWeights.SemiBold;
            area.Children.Add(heading);
            Panel choices = area;
            if (fullWidth)
            {
                choices = new WrapPanel();
                area.Children.Add(choices);
                included.Children.Add(area);
            }
            else
            {
                area.Width = 216;
                groups.Children.Add(area);
            }
            foreach (var (id, label) in available)
            {
                if (!suggestions.Add(id)) continue;
                var box = new CheckBox { Content = Wrapped(label), IsChecked = Includes(id) };
                boxes.Add((id, box));
                if (fullWidth) box.Width = 216;
                choices.Children.Add(box);
                box.Click += (_, _) =>
                {
                    if (updating) return;
                    if (box.IsChecked == true)
                    {
                        if (selected.Count >= maximum)
                            SetError(error, $"Remove an entry before selecting more than {maximum}.");
                        else selected.Add(id);
                    }
                    else selected.RemoveAll(item => string.Equals(item, id, StringComparison.OrdinalIgnoreCase));
                    Refresh();
                };
            }
        }
        if (interests)
        {
            foreach (var group in description.GetProperty("topic_groups").EnumerateArray())
                AddGroup(group[0].GetString()!, group[1].EnumerateArray()
                    .Select(item => (item[0].GetString()!, item[1].GetString()!)));
            AddGroup("Additional interests", defaults.Where(item => !suggestions.Contains(item))
                .Select(item => (item, TopicLabel(item))), fullWidth: true);
        }
        else AddGroup("Suggested categories", defaults.Select(item => (item, TopicLabel(item))), fullWidth: true);

        ActionButton(toolbar, "Select all suggestions", () =>
        {
            var missing = boxes.Select(b => b.Id).Where(id => !Includes(id)).ToArray();
            selected.AddRange(missing.Take(Math.Max(0, maximum - selected.Count)));
            Refresh();
            SetError(error, missing.Any(id => !Includes(id))
                ? $"Selected up to {maximum}. Remove entries to make room for other suggestions." : "");
        });
        ActionButton(toolbar, "Clear selections", () =>
        {
            selected.Clear();
            input.Clear();
            Refresh();
        });
        void AddEntry()
        {
            var item = input.Text.Trim();
            var message = item.Length == 0 ? "Enter a name before adding it." :
                item.EnumerateRunes().Count() > maxLength || item.Any(char.IsControl)
                    ? $"Use up to {maxLength} characters without line breaks or control characters." :
                Includes(item) ? "This entry is already selected." :
                selected.Count >= maximum ? $"Remove an entry before adding more than {maximum}." : "";
            SetError(error, message);
            if (message.Length != 0) { input.Focus(); return; }
            selected.Add(item);
            input.Clear();
            Refresh();
            input.Focus();
        }
        input.TextChanged += (_, _) =>
        {
            placeholder.Visibility = input.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
            SetError(error, "");
        };
        input.PreviewKeyDown += (_, e) =>
        {
            if (e.Key != Key.Enter) return;
            e.Handled = true;
            AddEntry();
        };
        add.Click += (_, _) => AddEntry();
        Refresh();
        readFields.Add(() => Remember(key, selected.ToArray()));
    }

    private static string PermissionGroup(string key) => key.Split('.')[0] switch
    {
        "knowledge" => "Knowledge and search",
        "evidence" or "visuals" => "Evidence and visual references",
        "resources" when key != "resources.inspect" => "Resources and attachments",
        "collections" => "Collections",
        "relevance" or "reassessment" => "Relevance and reassessment",
        "config" => "Configuration",
        "intelligence" or "processing" => "AI and processing",
        "inbox" or "sources" => "Inbox and sources",
        "queue" => "Queue and jobs",
        "external" => "Media acquisition",
        "monitor" or "providers" or "resources" => "Monitoring and diagnostics",
        _ => "Storage and maintenance"
    };

    private void AddPermissions(Panel host, JsonElement field)
    {
        var preset = Current("agent_policy");
        var baseline = preset.Length == 0 ? Strings(original["agent_grants"]) :
            Strings(description.GetProperty("agent_presets").GetProperty(preset));
        var selected = draft.TryGetValue("agent_grants", out var saved)
            ? Strings(JsonSerializer.SerializeToElement(saved)).ToHashSet() : baseline.ToHashSet();
        var state = Wrapped("", 13);
        host.Children.Add(state);
        var readable = Strings(description.GetProperty("agent_presets").GetProperty("read-only")).ToHashSet();
        var groups = field.GetProperty("choices").EnumerateArray()
            .GroupBy(item => PermissionGroup(item[0].GetString()!));
        var counts = new List<Action>();
        foreach (var group in groups)
        {
            var keys = group.Select(item => item[0].GetString()!).ToArray();
            var checks = new Dictionary<string, CheckBox>();
            var readKeys = keys.Where(key => readable.Contains(key)).ToArray();
            CheckBox? readGroup = null;
            Details(host, group.Key, area =>
            {
                if (readKeys.Length > 1)
                {
                    readGroup = new CheckBox { Content = "Read permissions in this group", IsThreeState = true };
                    area.Children.Add(readGroup);
                    readGroup.Click += (_, _) =>
                    {
                        var grant = !readKeys.All(selected.Contains);
                        foreach (var permission in readKeys)
                        {
                            if (grant) selected.Add(permission);
                            else selected.Remove(permission);
                            checks[permission].IsChecked = grant;
                        }
                        foreach (var refresh in counts) refresh();
                    };
                }
                foreach (var item in group)
                {
                    var id = item[0].GetString()!;
                    var check = new CheckBox { Content = Wrapped(item[1].GetString()!), IsChecked = selected.Contains(id) };
                    var help = Text(description.GetProperty("permission_help"), id);
                    if (help.Length != 0)
                    {
                        check.ToolTip = new ToolTip { Content = Wrapped(help), MaxWidth = 350 };
                        ToolTipService.SetShowsToolTipOnKeyboardFocus(check, true);
                        AutomationProperties.SetHelpText(check, help);
                    }
                    check.Click += (_, _) =>
                    {
                        if (check.IsChecked == true) selected.Add(id);
                        else selected.Remove(id);
                        foreach (var refresh in counts) refresh();
                    };
                    checks[id] = check;
                    area.Children.Add(check);
                }
            });
            var expander = (Expander)host.Children[host.Children.Count - 1];
            counts.Add(() =>
            {
                var count = keys.Count(key => selected.Contains(key));
                expander.Header = $"{group.Key} ({count}/{keys.Length})";
                if (readGroup is not null)
                {
                    var countRead = readKeys.Count(selected.Contains);
                    readGroup.IsChecked = countRead == 0 ? false : countRead == readKeys.Length ? true : null;
                }
                state.Text = selected.SetEquals(baseline)
                    ? $"Current policy grants {selected.Count} permissions."
                    : $"Custom policy with {selected.Count} permissions.";
            });
        }
        foreach (var refresh in counts) refresh();
        readFields.Add(() =>
        {
            if (selected.SetEquals(baseline)) draft.Remove("agent_grants");
            else draft["agent_grants"] = selected.OrderBy(id => id).ToArray();
        });
    }

    private void AddRetention(Panel panel, string key, string current)
    {
        var timed = current.Length > 1 && current[^1] == 'd' &&
            current[..^1].All(char.IsAsciiDigit);
        var mode = new ComboBox
        {
            ItemsSource = new Choice[] {
                new("discard", "Delete downloaded videos after extraction"),
                new("days", "Keep downloaded videos for a selected duration"),
                new("keep", "Keep downloaded videos indefinitely")
            },
            DisplayMemberPath = nameof(Choice.Name), SelectedValuePath = nameof(Choice.Id),
            SelectedValue = timed || invalidText.ContainsKey(key) ? "days" : current,
            MaxWidth = 400, HorizontalAlignment = HorizontalAlignment.Left
        };
        panel.Children.Add(new Label { Content = "Downloaded videos", Target = mode });
        panel.Children.Add(mode);
        if (!draft.ContainsKey(key))
            AddHelper(panel, description.GetProperty("retention_saved").GetBoolean()
                ? "This is the choice from your saved settings."
                : "This setup uses AKB’s default retention choice.");
        var row = new WrapPanel { Margin = new(0, 8, 0, 0) };
        var dayText = invalidText.GetValueOrDefault(key, timed ? current[..^1] : "30");
        var presets = new ComboBox { ItemsSource = new[] { "7 days", "30 days", "90 days", "365 days", "Custom" },
            Width = 145, Margin = new(0, 0, 8, 0) };
        presets.SelectedItem = !invalidText.ContainsKey(key) && dayText is "7" or "30" or "90" or "365"
            ? $"{dayText} days" : "Custom";
        AutomationProperties.SetName(presets, "Retention duration");
        row.Children.Add(presets);
        var days = new TextBox { Text = dayText, Width = 100 };
        var daysLabel = new Label { Content = RequiredText("Days"), Target = days, VerticalAlignment = VerticalAlignment.Center,
            Padding = new(8, 0, 0, 0) };
        AutomationProperties.SetName(days, "Custom retention days");
        row.Children.Add(days);
        row.Children.Add(daysLabel);
        panel.Children.Add(row);
        var error = RegisterField(key, mode, panel);
        AddHelper(panel, "AKB can delete expired videos when you run storage cleanup.");
        void Update()
        {
            row.Visibility = Equals(mode.SelectedValue, "days") ? Visibility.Visible : Visibility.Collapsed;
            days.Visibility = daysLabel.Visibility = Equals(presets.SelectedItem, "Custom")
                ? Visibility.Visible : Visibility.Collapsed;
            var active = Equals(mode.SelectedValue, "days") && Equals(presets.SelectedItem, "Custom");
            var message = active && !ValidDays(days.Text) ? "Enter 0 to 9,999 days." : "";
            SetError(error, message);
        }
        mode.SelectionChanged += (_, _) => Update();
        presets.SelectionChanged += (_, _) => Update();
        days.TextChanged += (_, _) => Update();
        Update();
        readFields.Add(() =>
        {
            var selected = (string?)mode.SelectedValue ?? current;
            if (selected == "days")
            {
                var raw = Equals(presets.SelectedItem, "Custom") ? days.Text :
                    ((string)presets.SelectedItem).Split(' ')[0];
                if (!ValidDays(raw))
                {
                    invalidText[key] = raw;
                    localErrors[key] = "Enter 0 to 9,999 days.";
                    return;
                }
                selected = raw + "d";
            }
            invalidText.Remove(key);
            localErrors.Remove(key);
            Remember(key, selected);
        });
    }

    private static bool ValidDays(string days) => days.Length is >= 1 and <= 4 &&
        int.TryParse(days, NumberStyles.None, CultureInfo.InvariantCulture, out _);
}
