using System.IO;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Win32;

namespace HiveMind.AKB;

/// <summary>
/// HiveMind WPF panel for Agent Knowledge Base.
/// Strictly binds all colors to HiveMind DynamicResource shell brushes and communicates
/// exclusively through AKB's documented CLI JSON and capture-folder contracts.
/// </summary>
public sealed class AkbPanel : UserControl, IDisposable
{
    private readonly AkbCliClient _client;
    private readonly Func<AkbBridgeSettings> _getSettings;
    private readonly Action<AkbBridgeSettings> _saveSettings;
    private readonly Action<bool> _notifyRunStateObserved;
    private readonly CancellationTokenSource _lifetimeCts = new();
    private readonly DispatcherTimer _pollTimer;

    private readonly Border _connectionBadgeHost;
    private readonly Border _statusToast;
    private readonly TextBlock _statusToastText;
    private readonly Dictionary<string, Button> _navButtons = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, FrameworkElement> _views = new(StringComparer.OrdinalIgnoreCase);
    private readonly ContentControl _viewHost;
    private string _activeTab = "overview";
    private bool _disposed;

    // Overview controls
    private TextBlock _statKnowledge = null!;
    private TextBlock _statSources = null!;
    private TextBlock _statResources = null!;
    private TextBlock _statVisuals = null!;
    private WrapPanel _ovStatusBadges = null!;
    private TextBlock _ovMonitorCaption = null!;
    private TextBlock _ovExternalNotice = null!;
    private Button _btnStartMonitor = null!;
    private Button _btnPauseMonitor = null!;
    private Button _btnResumeMonitor = null!;
    private Button _btnStopMonitor = null!;

    // Inbox controls
    private string _captureKind = "url";
    private string _deliveryMode = "direct";
    private TextBlock _capturePayloadLabel = null!;
    private TextBox _capturePayloadBox = null!;
    private TextBlock _capturePayloadHint = null!;
    private Button _browseFileBtn = null!;
    private TextBox _captureTitleBox = null!;
    private TextBox _captureCollectionBox = null!;
    private TextBox _captureNoteBox = null!;
    private Border _captureFeedbackBox = null!;
    private TextBlock _captureFeedbackText = null!;
    private WrapPanel _queueSummaryBadges = null!;
    private StackPanel _jobsListPanel = null!;

    // Knowledge controls
    private const int KnowledgePageSize = 20;
    private TextBox _searchBox = null!;
    private string _searchMode = "keyword";
    private Action<string> _setSearchModeUi = _ => { };
    private TextBox _searchCollectionBox = null!;
    private Button _clearSearchBtn = null!;
    private Button _loadMoreBtn = null!;
    private TextBlock _searchMetaText = null!;
    private StackPanel _searchResultsPanel = null!;
    private Expander? _expandedNote;
    private CancellationTokenSource? _noteRequest;
    private CancellationTokenSource? _searchRequest;
    private readonly List<AkbSearchHit> _loadedNotes = [];
    private int? _nextKnowledgeOffset;
    private int _totalKnowledgeCount;
    private int _knowledgeRequestSeq;

    // Collections & Resources controls
    private WrapPanel _collectionsPanel = null!;
    private StackPanel _resourcesPanel = null!;

    // Intelligence controls
    private StackPanel _intelligencePanel = null!;

    // Agents & Permissions controls
    private WrapPanel _agentsCardsPanel = null!;
    private StackPanel _permissionsPanel = null!;

    // Settings controls
    private TextBox _setExecutableBox = null!;
    private TextBox _setConfigBox = null!;
    private TextBox _setCaptureBox = null!;
    private string _setSearchMode = "keyword";
    private Action<string> _setSettingsSearchModeUi = _ => { };
    private TextBox _setPollBox = null!;
    private Border _setFeedbackBox = null!;
    private TextBlock _setFeedbackText = null!;

    public AkbPanel(
        AkbCliClient client,
        Func<AkbBridgeSettings> getSettings,
        Action<AkbBridgeSettings> saveSettings,
        Action<bool> notifyRunStateObserved)
    {
        _client = client;
        _getSettings = getSettings;
        _saveSettings = saveSettings;
        _notifyRunStateObserved = notifyRunStateObserved;
        _searchMode = _getSettings().DefaultSearchMode;
        _setSearchMode = _searchMode;

        var outerContainer = new DockPanel
        {
            Margin = new Thickness(18, 16, 18, 16),
            MaxWidth = 980,
            HorizontalAlignment = HorizontalAlignment.Stretch,
        };

        // Header + Navigation
        var headerStack = new StackPanel { Margin = new Thickness(0, 0, 0, 14) };

        var titleBar = new DockPanel { Margin = new Thickness(0, 0, 0, 10) };
        var rightTools = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        _connectionBadgeHost = new Border { VerticalAlignment = VerticalAlignment.Center, Margin = new Thickness(0, 0, 8, 0) };
        _connectionBadgeHost.Child = AkbTheme.CreateBadge("Checking", BadgeTone.Neutral);
        var refreshBtn = AkbTheme.CreateButton("Refresh", (_, _) => _ = RefreshActiveTabAsync(), iconPath: AkbIcons.Refresh, tooltip: "Refresh view");
        refreshBtn.Margin = new Thickness(0);
        rightTools.Children.Add(_connectionBadgeHost);
        rightTools.Children.Add(refreshBtn);
        DockPanel.SetDock(rightTools, Dock.Right);
        titleBar.Children.Add(rightTools);

        var brandRow = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        var brandBadge = new Border
        {
            Width = 36,
            Height = 36,
            CornerRadius = new CornerRadius(12),
            BorderThickness = new Thickness(1),
            Margin = new Thickness(0, 0, 12, 0),
            Child = AkbTheme.CreateIcon(AkbIcons.Brand, 18, AkbTheme.Accent, filled: true),
        };
        brandBadge.SetResourceReference(Border.BackgroundProperty, AkbTheme.Selected);
        brandBadge.SetResourceReference(Border.BorderBrushProperty, AkbTheme.Accent);
        brandRow.Children.Add(brandBadge);

        var brandText = new StackPanel { VerticalAlignment = VerticalAlignment.Center };
        brandText.Children.Add(AkbTheme.CreateHeading("AKB", 22));
        brandText.Children.Add(AkbTheme.CreateBody("Agent Knowledge Base", muted: true, size: 11.5));
        brandRow.Children.Add(brandText);
        titleBar.Children.Add(brandRow);
        headerStack.Children.Add(titleBar);

        var navBar = new WrapPanel();
        foreach (var (key, label, icon) in new[]
        {
            ("overview", "Overview", AkbIcons.Home),
            ("inbox", "Inbox", AkbIcons.Inbox),
            ("knowledge", "Knowledge", AkbIcons.Search),
            ("collections", "Collections", AkbIcons.Layers),
            ("intelligence", "Intelligence", AkbIcons.Spark),
            ("agents", "Agents", AkbIcons.Shield),
            ("settings", "Settings", AkbIcons.Sliders),
        })
        {
            var tabKey = key;
            var btn = AkbTheme.CreateNavButton(label, icon, (_, _) => SelectTab(tabKey));
            _navButtons[tabKey] = btn;
            navBar.Children.Add(btn);
        }
        headerStack.Children.Add(navBar);

        _statusToastText = AkbTheme.CreateBody(string.Empty, muted: false, size: 12);
        _statusToast = AkbTheme.CreateCard(_statusToastText, new Thickness(14, 9, 14, 9), AkbTheme.Panel, radius: 12);
        _statusToast.Margin = new Thickness(0, 8, 0, 0);
        _statusToast.Visibility = Visibility.Collapsed;
        headerStack.Children.Add(_statusToast);

        DockPanel.SetDock(headerStack, Dock.Top);
        outerContainer.Children.Add(headerStack);

        _views["overview"] = BuildOverviewView();
        _views["inbox"] = BuildInboxView();
        _views["knowledge"] = BuildKnowledgeView();
        _views["collections"] = BuildCollectionsView();
        _views["intelligence"] = BuildIntelligenceView();
        _views["agents"] = BuildAgentsView();
        _views["settings"] = BuildSettingsView();

        _viewHost = new ContentControl();
        var scroll = new ScrollViewer
        {
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled,
            Content = _viewHost,
        };
        outerContainer.Children.Add(scroll);
        Content = outerContainer;

        _pollTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromSeconds(Math.Clamp(_getSettings().PollSeconds, 5, 60)),
        };
        _pollTimer.Tick += (_, _) =>
        {
            if (!_disposed && IsVisible && _activeTab == "overview")
            {
                _ = RefreshOverviewAsync(silent: true);
            }
        };

        SelectTab("overview", triggerLoad: false);
        Loaded += (_, _) =>
        {
            if (!_disposed)
            {
                _pollTimer.Start();
                _ = RefreshActiveTabAsync();
            }
        };
    }

    public void ShowSettings()
    {
        if (_disposed) return;
        Dispatcher.Invoke(() => SelectTab("settings"));
    }

    private void SelectTab(string tabKey, bool triggerLoad = true)
    {
        if (!_views.TryGetValue(tabKey, out var view)) return;
        if (_activeTab == "knowledge" && tabKey != "knowledge")
        {
            ++_knowledgeRequestSeq;
            _searchRequest?.Cancel();
            CollapseKnowledgeNote();
        }
        _activeTab = tabKey;
        _viewHost.Content = view;
        HideToast();

        foreach (var kv in _navButtons)
        {
            AkbTheme.SetNavSelected(kv.Value, string.Equals(kv.Key, tabKey, StringComparison.OrdinalIgnoreCase));
        }

        if (triggerLoad)
        {
            _ = RefreshActiveTabAsync();
        }
    }

    private Task RefreshActiveTabAsync() => _activeTab switch
    {
        "overview" => RefreshOverviewAsync(silent: false),
        "inbox" => RefreshInboxAsync(),
        "knowledge" => RefreshKnowledgeOnOpenAsync(),
        "collections" => RefreshCollectionsAsync(),
        "intelligence" => RefreshIntelligenceAsync(),
        "agents" => RefreshAgentsAsync(),
        "settings" => LoadSettingsIntoFormAsync(),
        _ => Task.CompletedTask,
    };

    private void ShowToast(string message, bool isError = false)
    {
        if (_disposed) return;
        Dispatcher.InvokeAsync(() =>
        {
            if (_disposed) return;
            _statusToastText.Text = message;
            _statusToast.SetResourceReference(Border.BorderBrushProperty, isError ? AkbTheme.Danger : AkbTheme.Accent);
            _statusToast.Visibility = Visibility.Visible;
        });
    }

    private void HideToast()
    {
        if (_disposed) return;
        Dispatcher.InvokeAsync(() =>
        {
            if (!_disposed) _statusToast.Visibility = Visibility.Collapsed;
        });
    }

    private void SetConnectionBadge(string label, BadgeTone tone)
    {
        if (_disposed) return;
        Dispatcher.InvokeAsync(() =>
        {
            if (!_disposed) _connectionBadgeHost.Child = AkbTheme.CreateBadge(label, tone);
        });
    }

    #region 1. Overview

    private FrameworkElement BuildOverviewView()
    {
        var stack = new StackPanel();

        var hero = new DockPanel();
        var ctaRow = new WrapPanel { VerticalAlignment = VerticalAlignment.Center };
        ctaRow.Children.Add(AkbTheme.CreateButton("Add to AKB", (_, _) => SelectTab("inbox"), primary: true, iconPath: AkbIcons.Plus));
        ctaRow.Children.Add(AkbTheme.CreateButton("Search notes", (_, _) => SelectTab("knowledge"), iconPath: AkbIcons.Search));
        DockPanel.SetDock(ctaRow, Dock.Right);
        hero.Children.Add(ctaRow);

        var heroTitle = AkbTheme.CreateSectionTitle("Overview");
        heroTitle.Margin = new Thickness(0, 0, 14, 0);
        heroTitle.VerticalAlignment = VerticalAlignment.Center;
        hero.Children.Add(heroTitle);

        var heroCard = AkbTheme.CreateCard(hero, new Thickness(20, 14, 20, 14));
        heroCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(heroCard);

        var statsGrid = new WrapPanel { Margin = new Thickness(0, 0, 0, 5) };
        statsGrid.Children.Add(AkbTheme.CreateStatTile(AkbIcons.Book, "Notes", out _statKnowledge, "Extracted and searchable notes"));
        statsGrid.Children.Add(AkbTheme.CreateStatTile(AkbIcons.Inbox, "Sources", out _statSources, "Saved links, text notes, and files"));
        statsGrid.Children.Add(AkbTheme.CreateStatTile(AkbIcons.Layers, "Resources", out _statResources, "Prompts, skills, repositories, and tools"));
        statsGrid.Children.Add(AkbTheme.CreateStatTile(AkbIcons.Spark, "Visuals", out _statVisuals, "Saved image frames attached to notes"));
        stack.Children.Add(statsGrid);

        var monitorBody = new StackPanel();
        monitorBody.Children.Add(AkbTheme.CreateSectionHeader("Background monitor", iconPath: AkbIcons.Cpu));

        _ovStatusBadges = new WrapPanel { Margin = new Thickness(0, 0, 0, 8) };
        _ovStatusBadges.Children.Add(AkbTheme.CreateBadge("Checking", BadgeTone.Neutral));
        monitorBody.Children.Add(_ovStatusBadges);

        _ovMonitorCaption = AkbTheme.CreateBody("Checking status...", muted: true, size: 12);
        _ovMonitorCaption.Margin = new Thickness(0, 0, 0, 10);
        monitorBody.Children.Add(_ovMonitorCaption);

        var controls = new WrapPanel();
        _btnStartMonitor = AkbTheme.CreateButton("Start monitor", (_, _) => _ = RunServiceActionAsync("start"), primary: true);
        _btnPauseMonitor = AkbTheme.CreateButton("Pause", (_, _) => _ = RunServiceActionAsync("pause"));
        _btnResumeMonitor = AkbTheme.CreateButton("Resume", (_, _) => _ = RunServiceActionAsync("resume"));
        _btnStopMonitor = AkbTheme.CreateButton("Stop", (_, _) => _ = RunServiceActionAsync("stop"), danger: true);
        controls.Children.Add(_btnStartMonitor);
        controls.Children.Add(_btnPauseMonitor);
        controls.Children.Add(_btnResumeMonitor);
        controls.Children.Add(_btnStopMonitor);
        monitorBody.Children.Add(controls);

        _ovExternalNotice = AkbTheme.CreateBody(string.Empty, muted: true, size: 11);
        _ovExternalNotice.Margin = new Thickness(0, 8, 0, 0);
        _ovExternalNotice.Visibility = Visibility.Collapsed;
        monitorBody.Children.Add(_ovExternalNotice);

        stack.Children.Add(AkbTheme.CreateCard(monitorBody));
        return stack;
    }

    private async Task RefreshOverviewAsync(bool silent)
    {
        if (_disposed) return;
        if (!silent) SetConnectionBadge("Updating", BadgeTone.Neutral);
        try
        {
            var trayTask = _client.GetTrayStatusAsync(_lifetimeCts.Token);
            var statsTask = _client.GetStatsAsync(_lifetimeCts.Token);
            var capTask = _client.GetCaptureStatusAsync(_lifetimeCts.Token);
            await Task.WhenAll(trayTask, statsTask, capTask).ConfigureAwait(false);

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;

                if (trayTask.Result.Succeeded)
                {
                    var snap = AkbJsonParsers.ParseTrayStatus(trayTask.Result.Stdout);
                    _notifyRunStateObserved(snap.MonitorRunning);
                    SetConnectionBadge("Connected", BadgeTone.Accent);

                    _ovStatusBadges.Children.Clear();
                    var (monLabel, monTone) = snap.MonitorRunning
                        ? (snap.MonitorPaused ? ("Paused", BadgeTone.Neutral) : ("Running", BadgeTone.Accent))
                        : ("Stopped", BadgeTone.Neutral);
                    _ovStatusBadges.Children.Add(AkbTheme.CreateBadge(monLabel, monTone));

                    var qLabel = snap.QueueReconciliationRequired > 0
                        ? $"Queue: {snap.QueueReconciliationRequired} need review"
                        : (snap.QueueEligibleNow > 0 ? $"Queue: {snap.QueueEligibleNow} waiting" : "Queue: empty");
                    var qTone = snap.QueueReconciliationRequired > 0
                        ? BadgeTone.Danger
                        : (snap.QueueEligibleNow > 0 ? BadgeTone.Accent : BadgeTone.Neutral);
                    _ovStatusBadges.Children.Add(AkbTheme.CreateBadge(qLabel, qTone));

                    _ovStatusBadges.Children.Add(AkbTheme.CreateBadge(
                        $"Telegram: {snap.TelegramLabel}",
                        snap.TelegramEnabled ? BadgeTone.Accent : BadgeTone.Neutral));

                    if (capTask.Result.Succeeded)
                    {
                        var cap = AkbJsonParsers.ParseCaptureStatus(capTask.Result.Stdout);
                        _ovStatusBadges.Children.Add(AkbTheme.CreateBadge(
                            cap.Configured ? (cap.Available ? "Capture folder: ready" : "Capture folder: unavailable") : "Capture folder: not set",
                            cap.Configured && cap.Available ? BadgeTone.Accent : BadgeTone.Neutral));
                    }

                    _ovStatusBadges.Children.Add(AkbTheme.CreateBadge(
                        snap.UnattendedExternalEnabled
                            ? (snap.UnattendedDailyLimitReached
                                ? $"Cloud AI: 0/{snap.UnattendedDailyLimit} left"
                                : $"Cloud AI: {snap.UnattendedRemainingToday}/{snap.UnattendedDailyLimit} left")
                            : "Local AI only",
                        snap.UnattendedDailyLimitReached ? BadgeTone.Danger : (snap.UnattendedExternalEnabled ? BadgeTone.Accent : BadgeTone.Neutral)));

                    _ovMonitorCaption.Text = snap.MonitorRunning
                        ? (snap.MonitorPaused
                            ? "Processing is paused. Resume when ready."
                            : (string.IsNullOrWhiteSpace(snap.ActiveStage)
                                ? "Watching for new items."
                                : $"Processing: {snap.ActiveStage}"))
                        : "Monitor is stopped. Start it for automatic processing, or run items manually in Inbox.";

                    _btnStartMonitor.IsEnabled = !snap.MonitorRunning;
                    _btnPauseMonitor.IsEnabled = snap.MonitorRunning && !snap.MonitorPaused;
                    _btnResumeMonitor.IsEnabled = snap.MonitorRunning && snap.MonitorPaused;
                    _btnStopMonitor.IsEnabled = snap.MonitorRunning;

                    if (snap.UnattendedExternalEnabled)
                    {
                        _ovExternalNotice.Text = snap.UnattendedNotice;
                        _ovExternalNotice.Visibility = Visibility.Visible;
                    }
                    else
                    {
                        _ovExternalNotice.Visibility = Visibility.Collapsed;
                    }
                }
                else
                {
                    SetConnectionBadge("Offline", BadgeTone.Danger);
                    _ovStatusBadges.Children.Clear();
                    _ovStatusBadges.Children.Add(AkbTheme.CreateBadge("Offline", BadgeTone.Danger));
                    _ovMonitorCaption.Text = trayTask.Result.ErrorMessage ?? "Open Settings to set the AKB executable and config file.";
                    _btnStartMonitor.IsEnabled = false;
                    _btnPauseMonitor.IsEnabled = false;
                    _btnResumeMonitor.IsEnabled = false;
                    _btnStopMonitor.IsEnabled = false;
                }

                if (statsTask.Result.Succeeded)
                {
                    var st = AkbJsonParsers.ParseStats(statsTask.Result.Stdout);
                    _statKnowledge.Text = st.TotalKnowledge.ToString();
                    _statSources.Text = st.TotalSources.ToString();
                    _statResources.Text = st.TotalResources.ToString();
                    _statVisuals.Text = st.TotalVisuals.ToString();
                }
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    private async Task RunServiceActionAsync(string action)
    {
        if (_disposed) return;
        ShowToast(action switch
        {
            "start" => "Starting monitor...",
            "stop" => "Stopping monitor...",
            "pause" => "Pausing monitor...",
            "resume" => "Resuming monitor...",
            _ => "Updating monitor...",
        });
        try
        {
            var res = await _client.SetServiceActionAsync(action, _lifetimeCts.Token).ConfigureAwait(false);
            if (res.Succeeded)
            {
                if (action is "start" or "stop") _notifyRunStateObserved(action == "start");
                ShowToast(action switch
                {
                    "start" => "Monitor started.",
                    "stop" => "Monitor stopped.",
                    "pause" => "Processing paused.",
                    "resume" => "Processing resumed.",
                    _ => "Monitor updated.",
                });
            }
            else
            {
                ShowToast(res.ErrorMessage ?? $"Could not {action} monitor.", isError: true);
            }
            await RefreshOverviewAsync(silent: true).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    #endregion

    #region 2. Inbox & Queue

    private FrameworkElement BuildInboxView()
    {
        var stack = new StackPanel();

        var form = new StackPanel();
        form.Children.Add(AkbTheme.CreateSectionHeader("Add to AKB", iconPath: AkbIcons.Plus));

        var modeBar = AkbTheme.CreateSegmentedSelector(
            [
                ("url", "Link", AkbIcons.Link),
                ("text", "Note", AkbIcons.TextNote),
                ("file", "File", AkbIcons.File),
            ],
            "url",
            kind =>
            {
                _captureKind = kind;
                UpdateCaptureKindUi();
            },
            out _);
        modeBar.Margin = new Thickness(0, 0, 0, 12);
        form.Children.Add(modeBar);

        _capturePayloadLabel = new TextBlock
        {
            Text = "Link",
            FontSize = 12,
            FontWeight = FontWeights.Medium,
            Margin = new Thickness(2, 0, 0, 5),
        };
        _capturePayloadLabel.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Text);
        form.Children.Add(_capturePayloadLabel);

        var payloadDock = new DockPanel { Margin = new Thickness(0, 0, 0, 12) };
        _browseFileBtn = AkbTheme.CreateButton("Browse...", (_, _) => BrowseLocalFile(), iconPath: AkbIcons.Folder);
        _browseFileBtn.Margin = new Thickness(8, 0, 0, 0);
        _browseFileBtn.Visibility = Visibility.Collapsed;
        DockPanel.SetDock(_browseFileBtn, Dock.Right);
        payloadDock.Children.Add(_browseFileBtn);

        var payloadBox = new TextBox
        {
            FontSize = 12.5,
            Padding = new Thickness(12, 8, 12, 8),
            MinHeight = 36,
            BorderThickness = new Thickness(0),
            Background = System.Windows.Media.Brushes.Transparent,
            VerticalContentAlignment = VerticalAlignment.Center,
        };
        payloadBox.SetResourceReference(Control.ForegroundProperty, AkbTheme.Text);
        payloadBox.SetResourceReference(TextBox.CaretBrushProperty, AkbTheme.Ink);

        _capturePayloadHint = new TextBlock
        {
            Text = "https://example.com/article",
            FontSize = 12.5,
            Margin = new Thickness(14, 0, 12, 0),
            VerticalAlignment = VerticalAlignment.Center,
            IsHitTestVisible = false,
            TextTrimming = TextTrimming.CharacterEllipsis,
        };
        _capturePayloadHint.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Hint);
        payloadBox.TextChanged += (_, _) =>
        {
            _capturePayloadHint.Visibility = string.IsNullOrEmpty(payloadBox.Text) ? Visibility.Visible : Visibility.Collapsed;
        };

        var payloadGrid = new Grid();
        payloadGrid.Children.Add(_capturePayloadHint);
        payloadGrid.Children.Add(payloadBox);
        var payloadShell = new Border
        {
            CornerRadius = new CornerRadius(14),
            BorderThickness = new Thickness(1),
            Child = payloadGrid,
        };
        payloadShell.SetResourceReference(Border.BackgroundProperty, AkbTheme.Panel);
        payloadShell.SetResourceReference(Border.BorderBrushProperty, AkbTheme.Border);
        payloadBox.GotKeyboardFocus += (_, _) => payloadShell.SetResourceReference(Border.BorderBrushProperty, AkbTheme.Accent);
        payloadBox.LostKeyboardFocus += (_, _) => payloadShell.SetResourceReference(Border.BorderBrushProperty, AkbTheme.Border);
        _capturePayloadBox = payloadBox;

        payloadDock.Children.Add(payloadShell);
        form.Children.Add(payloadDock);

        var metaRow = new WrapPanel();
        var titleField = AkbTheme.CreateLabeledField("Title", "Optional", out _captureTitleBox);
        titleField.Width = 310;
        titleField.Margin = new Thickness(0, 0, 14, 10);
        var colField = AkbTheme.CreateLabeledField("Collection", "Optional, e.g. Reading", out _captureCollectionBox);
        colField.Width = 260;
        colField.Margin = new Thickness(0, 0, 0, 10);
        metaRow.Children.Add(titleField);
        metaRow.Children.Add(colField);
        form.Children.Add(metaRow);

        var noteField = AkbTheme.CreateLabeledField("Additional note", "Optional context", out _captureNoteBox, multiline: true, minHeight: 56);
        noteField.MaxWidth = 584;
        noteField.HorizontalAlignment = HorizontalAlignment.Left;
        form.Children.Add(noteField);

        var submitRow = new WrapPanel { Margin = new Thickness(0, 2, 0, 8) };
        submitRow.Children.Add(AkbTheme.CreateButton("Add to AKB", (_, _) => _ = SubmitCaptureAsync(), primary: true, iconPath: AkbIcons.Plus));
        submitRow.Children.Add(AkbTheme.CreateButton("Process next item", (_, _) => _ = RunOneLocalJobAsync(null), tooltip: "Process one queued item locally without downloading video"));
        form.Children.Add(submitRow);

        _captureFeedbackText = AkbTheme.CreateBody(string.Empty, size: 12);
        _captureFeedbackBox = AkbTheme.CreateCard(_captureFeedbackText, new Thickness(12, 8, 12, 8), AkbTheme.Panel, radius: 12);
        _captureFeedbackBox.Margin = new Thickness(0, 4, 0, 10);
        _captureFeedbackBox.Visibility = Visibility.Collapsed;
        form.Children.Add(_captureFeedbackBox);

        var deliveryBody = new StackPanel();
        var deliverySelector = AkbTheme.CreateSegmentedSelector(
            [
                ("direct", "Direct inbox", null),
                ("folder", "Capture folder", null),
            ],
            "direct",
            mode => _deliveryMode = mode,
            out _);
        deliverySelector.Margin = new Thickness(0, 0, 0, 8);
        deliveryBody.Children.Add(deliverySelector);
        deliveryBody.Children.Add(AkbTheme.CreateBody(
            "Direct inbox queues items immediately. Capture folder writes a capture file for the monitor to collect.",
            muted: true,
            size: 11.5));
        form.Children.Add(AkbTheme.CreateExpander("Delivery options", deliveryBody, expanded: false));

        var composerCard = AkbTheme.CreateCard(form);
        composerCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(composerCard);

        var queueBody = new StackPanel();
        queueBody.Children.Add(AkbTheme.CreateSectionHeader("Queue", iconPath: AkbIcons.Inbox));
        _queueSummaryBadges = new WrapPanel { Margin = new Thickness(0, 0, 0, 10) };
        queueBody.Children.Add(_queueSummaryBadges);
        _jobsListPanel = new StackPanel();
        queueBody.Children.Add(_jobsListPanel);
        stack.Children.Add(AkbTheme.CreateCard(queueBody));

        return stack;
    }

    private void UpdateCaptureKindUi()
    {
        _browseFileBtn.Visibility = _captureKind == "file" ? Visibility.Visible : Visibility.Collapsed;
        switch (_captureKind)
        {
            case "url":
                _capturePayloadLabel.Text = "Link";
                _capturePayloadHint.Text = "https://example.com/article";
                _capturePayloadBox.AcceptsReturn = false;
                _capturePayloadBox.TextWrapping = TextWrapping.NoWrap;
                _capturePayloadBox.MinHeight = 36;
                _capturePayloadBox.VerticalContentAlignment = VerticalAlignment.Center;
                _capturePayloadHint.VerticalAlignment = VerticalAlignment.Center;
                _capturePayloadHint.Margin = new Thickness(14, 0, 12, 0);
                break;
            case "text":
                _capturePayloadLabel.Text = "Note";
                _capturePayloadHint.Text = "Paste or write text to save";
                _capturePayloadBox.AcceptsReturn = true;
                _capturePayloadBox.TextWrapping = TextWrapping.Wrap;
                _capturePayloadBox.MinHeight = 84;
                _capturePayloadBox.VerticalContentAlignment = VerticalAlignment.Top;
                _capturePayloadHint.VerticalAlignment = VerticalAlignment.Top;
                _capturePayloadHint.Margin = new Thickness(14, 9, 12, 0);
                break;
            default:
                _capturePayloadLabel.Text = "File";
                _capturePayloadHint.Text = "Markdown, text, or image file (.md, .txt, .png, .jpg, .webp)";
                _capturePayloadBox.AcceptsReturn = false;
                _capturePayloadBox.TextWrapping = TextWrapping.NoWrap;
                _capturePayloadBox.MinHeight = 36;
                _capturePayloadBox.VerticalContentAlignment = VerticalAlignment.Center;
                _capturePayloadHint.VerticalAlignment = VerticalAlignment.Center;
                _capturePayloadHint.Margin = new Thickness(14, 0, 12, 0);
                break;
        }
    }

    private void BrowseLocalFile()
    {
        var dlg = new OpenFileDialog
        {
            Title = "Choose a file",
            Filter = "Supported files|*.md;*.markdown;*.txt;*.png;*.jpg;*.jpeg;*.webp|All files|*.*",
            CheckFileExists = true,
        };
        if (dlg.ShowDialog() == true)
        {
            _capturePayloadBox.Text = dlg.FileName;
        }
    }

    private async Task SubmitCaptureAsync()
    {
        if (_disposed) return;
        var payload = _capturePayloadBox.Text ?? string.Empty;
        var title = _captureTitleBox.Text;
        var note = _captureNoteBox.Text;
        var collection = _captureCollectionBox.Text;

        if (string.IsNullOrWhiteSpace(payload))
        {
            ShowCaptureFeedback("Add a link, note, or file first.", isError: true);
            return;
        }

        ShowCaptureFeedback("Saving...", isError: false);
        try
        {
            if (_deliveryMode == "folder")
            {
                var targetDir = _getSettings().CaptureDirectory;
                if (string.IsNullOrWhiteSpace(targetDir))
                {
                    var capRes = await _client.GetCaptureStatusAsync(_lifetimeCts.Token).ConfigureAwait(false);
                    if (capRes.Succeeded) targetDir = AkbJsonParsers.ParseCaptureStatus(capRes.Stdout).Directory;
                }

                var writeRes = _captureKind switch
                {
                    "url" => AkbCaptureWriter.WriteUrlCapture(targetDir, payload, title, note, collection),
                    "text" => AkbCaptureWriter.WriteTextCapture(targetDir, payload, title, note, collection),
                    _ => AkbCaptureWriter.WriteAttachmentCapture(targetDir, payload, title, note, collection),
                };

                await Dispatcher.InvokeAsync(() =>
                {
                    if (_disposed) return;
                    ShowCaptureFeedback(writeRes.Message, isError: !writeRes.Saved);
                    if (writeRes.Saved) ClearCaptureForm();
                });
                return;
            }

            var res = _captureKind switch
            {
                "url" => await _client.SubmitInboxUrlAsync(payload, title, note, collection, _lifetimeCts.Token).ConfigureAwait(false),
                "text" => await _client.SubmitInboxTextAsync(payload, title, note, collection, _lifetimeCts.Token).ConfigureAwait(false),
                _ => await _client.SubmitInboxFileAsync(payload, title, note, collection, _lifetimeCts.Token).ConfigureAwait(false),
            };

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                if (res.Succeeded)
                {
                    ShowCaptureFeedback("Saved and queued.", isError: false);
                    ClearCaptureForm();
                }
                else
                {
                    ShowCaptureFeedback(res.ErrorMessage ?? "Could not save item.", isError: true);
                }
            });

            if (res.Succeeded)
            {
                await RefreshInboxAsync().ConfigureAwait(false);
            }
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    private void ClearCaptureForm()
    {
        _capturePayloadBox.Text = string.Empty;
        _captureTitleBox.Text = string.Empty;
        _captureNoteBox.Text = string.Empty;
    }

    private void ShowCaptureFeedback(string message, bool isError)
    {
        _captureFeedbackText.Text = message;
        _captureFeedbackBox.SetResourceReference(Border.BorderBrushProperty, isError ? AkbTheme.Danger : AkbTheme.Accent);
        _captureFeedbackBox.Visibility = Visibility.Visible;
    }

    private async Task RefreshInboxAsync()
    {
        if (_disposed) return;
        try
        {
            var res = await _client.ListJobsAsync(_lifetimeCts.Token).ConfigureAwait(false);
            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                _queueSummaryBadges.Children.Clear();
                _jobsListPanel.Children.Clear();

                if (!res.Succeeded)
                {
                    _jobsListPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Queue unavailable",
                        res.ErrorMessage ?? "Check your connection in Settings."));
                    return;
                }

                var jobs = AkbJsonParsers.ParseJobs(res.Stdout);
                var queued = jobs.Count(j => j.State is "queued" or "deferred" or "retry_wait");
                var active = jobs.Count(j => j.State is "claimed" or "running");
                var attention = jobs.Count(j => j.State is "blocked" or "failed");
                var completed = jobs.Count(j => j.State == "completed");

                _queueSummaryBadges.Children.Add(AkbTheme.CreateBadge($"Waiting: {queued}", queued > 0 ? BadgeTone.Accent : BadgeTone.Neutral));
                if (active > 0) _queueSummaryBadges.Children.Add(AkbTheme.CreateBadge($"Processing: {active}", BadgeTone.Accent));
                if (attention > 0) _queueSummaryBadges.Children.Add(AkbTheme.CreateBadge($"Needs review: {attention}", BadgeTone.Danger));
                if (completed > 0) _queueSummaryBadges.Children.Add(AkbTheme.CreateBadge($"Done: {completed}", BadgeTone.Neutral, showDot: false));

                if (jobs.Count == 0)
                {
                    _jobsListPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Inbox,
                        "Queue is empty",
                        "Items you add appear here."));
                    return;
                }

                foreach (var job in jobs)
                {
                    var cardStack = new StackPanel();
                    var topRow = new DockPanel { Margin = new Thickness(0, 0, 0, 5) };
                    var (friendlyState, stateTone) = FormatJobState(job.State);
                    var badge = AkbTheme.CreateBadge(friendlyState, stateTone);
                    badge.Margin = new Thickness(8, 0, 0, 0);
                    DockPanel.SetDock(badge, Dock.Right);
                    topRow.Children.Add(badge);

                    var title = new TextBlock
                    {
                        Text = FormatJobType(job.JobType),
                        FontSize = 13,
                        FontWeight = FontWeights.SemiBold,
                        TextTrimming = TextTrimming.CharacterEllipsis,
                        VerticalAlignment = VerticalAlignment.Center,
                    };
                    title.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Ink);
                    topRow.Children.Add(title);
                    cardStack.Children.Add(topRow);

                    var metaText = job.Attempts > 0
                        ? $"{job.SourceId} (attempt {job.Attempts} of {job.MaxAttempts})"
                        : job.SourceId;
                    var sub = AkbTheme.CreateBody(metaText, muted: true, size: 11.5);
                    sub.ToolTip = $"Job ID: {job.Id}";
                    cardStack.Children.Add(sub);

                    if (!string.IsNullOrWhiteSpace(job.BlockedReason) || !string.IsNullOrWhiteSpace(job.LastErrorSummary))
                    {
                        var reasonText = string.IsNullOrWhiteSpace(job.LastErrorSummary)
                            ? $"Waiting: {job.BlockedReason.Replace('_', ' ')}"
                            : job.LastErrorSummary;
                        var note = AkbTheme.CreateBody(reasonText, muted: true, size: 11.5);
                        note.Margin = new Thickness(0, 5, 0, 0);
                        cardStack.Children.Add(note);
                    }

                    var actions = new WrapPanel { Margin = new Thickness(0, 8, 0, 0) };
                    var jid = job.Id;
                    if (job.State is "queued" or "deferred" or "retry_wait")
                    {
                        actions.Children.Add(AkbTheme.CreateButton("Process now", (_, _) => _ = RunOneLocalJobAsync(jid), primary: true));
                        actions.Children.Add(AkbTheme.CreateButton("Pause", (_, _) => _ = ControlJobAsync("pause", jid)));
                    }
                    if (job.State == "paused")
                    {
                        actions.Children.Add(AkbTheme.CreateButton("Resume", (_, _) => _ = ControlJobAsync("resume", jid), primary: true));
                    }
                    if (job.State is "failed" or "canceled" or "blocked")
                    {
                        actions.Children.Add(AkbTheme.CreateButton("Retry", (_, _) => _ = ControlJobAsync("retry", jid)));
                    }
                    if (job.State is not "completed" and not "canceled")
                    {
                        actions.Children.Add(AkbTheme.CreateButton("Cancel", (_, _) => _ = ControlJobAsync("cancel", jid), danger: true));
                    }

                    if (actions.Children.Count > 0)
                    {
                        cardStack.Children.Add(actions);
                    }

                    var itemCard = AkbTheme.CreateCard(cardStack, new Thickness(14, 12, 14, 12), AkbTheme.Panel, radius: 14);
                    itemCard.Margin = new Thickness(0, 0, 0, 8);
                    _jobsListPanel.Children.Add(itemCard);
                }
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    private static (string Label, BadgeTone Tone) FormatJobState(string state) => state switch
    {
        "queued" => ("Queued", BadgeTone.Accent),
        "claimed" or "running" => ("Processing", BadgeTone.Accent),
        "completed" => ("Done", BadgeTone.Neutral),
        "paused" => ("Paused", BadgeTone.Neutral),
        "deferred" or "retry_wait" => ("Waiting", BadgeTone.Neutral),
        "blocked" => ("Needs review", BadgeTone.Danger),
        "failed" => ("Failed", BadgeTone.Danger),
        "canceled" => ("Canceled", BadgeTone.Neutral),
        _ => (state, BadgeTone.Neutral),
    };

    private static string FormatJobType(string jobType) => jobType switch
    {
        "extract" => "Extract note",
        "reprocess" => "Reprocess source",
        "reassess" => "Check relevance",
        _ => jobType,
    };

    private async Task ControlJobAsync(string action, string jobId)
    {
        if (_disposed) return;
        ShowToast($"Updating item ({action})...");
        var res = await _client.ControlJobAsync(action, jobId, _lifetimeCts.Token).ConfigureAwait(false);
        ShowToast(res.Succeeded ? "Queue updated." : (res.ErrorMessage ?? "Could not update item."), isError: !res.Succeeded);
        await RefreshInboxAsync().ConfigureAwait(false);
    }

    private async Task RunOneLocalJobAsync(string? jobId)
    {
        if (_disposed) return;
        ShowToast("Processing one item locally...");
        var res = await _client.RunOneLocalJobAsync(jobId, _lifetimeCts.Token).ConfigureAwait(false);
        ShowToast(res.Succeeded ? "Processing finished." : (res.ErrorMessage ?? "Processing failed."), isError: !res.Succeeded);
        await RefreshInboxAsync().ConfigureAwait(false);
    }

    #endregion

    #region 3. Knowledge

    private FrameworkElement BuildKnowledgeView()
    {
        var stack = new StackPanel();

        var searchBody = new StackPanel();
        searchBody.Children.Add(AkbTheme.CreateSectionHeader("Search", iconPath: AkbIcons.Search));

        var searchRow = new DockPanel { Margin = new Thickness(0, 0, 0, 10) };
        _clearSearchBtn = AkbTheme.CreateButton("Clear", (_, _) => ClearKnowledgeFilters());
        _clearSearchBtn.Margin = new Thickness(8, 0, 0, 0);
        _clearSearchBtn.IsEnabled = false;
        DockPanel.SetDock(_clearSearchBtn, Dock.Right);
        searchRow.Children.Add(_clearSearchBtn);

        var searchBtn = AkbTheme.CreateButton("Search", (_, _) => _ = LoadKnowledgeAsync(reset: true), primary: true, iconPath: AkbIcons.Search);
        searchBtn.Margin = new Thickness(8, 0, 0, 0);
        DockPanel.SetDock(searchBtn, Dock.Right);
        searchRow.Children.Add(searchBtn);

        var searchInput = AkbTheme.CreateInputWithPlaceholder("Search notes, quotes, or topics", out _searchBox);
        _searchBox.KeyDown += (_, e) =>
        {
            if (e.Key == Key.Enter)
            {
                e.Handled = true;
                _ = LoadKnowledgeAsync(reset: true);
            }
        };
        _searchBox.TextChanged += (_, _) => ScheduleKnowledgeSearch();
        searchRow.Children.Add(searchInput);
        searchBody.Children.Add(searchRow);

        var filterRow = new WrapPanel { Margin = new Thickness(0, 0, 0, 5) };
        var modeGroup = new StackPanel { Margin = new Thickness(0, 0, 16, 6) };
        modeGroup.Children.Add(AkbTheme.CreateBody("Mode", muted: true, size: 11));
        var modeBar = AkbTheme.CreateSegmentedSelector(
            [
                ("keyword", "Keyword", null),
                ("semantic", "Meaning", null),
                ("hybrid", "Hybrid", null),
            ],
            _searchMode,
            mode =>
            {
                _searchMode = mode;
                _ = LoadKnowledgeAsync(reset: true);
            },
            out _setSearchModeUi);
        modeBar.Margin = new Thickness(0, 4, 0, 0);
        modeBar.ToolTip = "Keyword matches exact words. Meaning matches related concepts locally. Hybrid combines both.";
        modeGroup.Children.Add(modeBar);

        var colGroup = new StackPanel { Width = 230, Margin = new Thickness(0, 0, 0, 6) };
        colGroup.Children.Add(AkbTheme.CreateBody("Collection", muted: true, size: 11));
        var colInput = AkbTheme.CreateInputWithPlaceholder("All collections", out _searchCollectionBox);
        colInput.Margin = new Thickness(0, 4, 0, 0);
        _searchCollectionBox.KeyDown += (_, e) =>
        {
            if (e.Key == Key.Enter)
            {
                e.Handled = true;
                _ = LoadKnowledgeAsync(reset: true);
            }
        };
        _searchCollectionBox.TextChanged += (_, _) => ScheduleKnowledgeSearch();
        colGroup.Children.Add(colInput);

        filterRow.Children.Add(modeGroup);
        filterRow.Children.Add(colGroup);
        searchBody.Children.Add(filterRow);

        _searchMetaText = AkbTheme.CreateBody("Loading notes...", muted: true, size: 11.5);
        _searchMetaText.Margin = new Thickness(2, 4, 0, 0);
        searchBody.Children.Add(_searchMetaText);

        var searchCard = AkbTheme.CreateCard(searchBody);
        searchCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(searchCard);

        _searchResultsPanel = new StackPanel();
        _loadMoreBtn = AkbTheme.CreateButton("Load more", (_, _) => _ = LoadKnowledgeAsync(reset: false));
        _loadMoreBtn.HorizontalAlignment = HorizontalAlignment.Left;
        _loadMoreBtn.Margin = new Thickness(0, 6, 0, 0);
        _loadMoreBtn.Visibility = Visibility.Collapsed;

        var resultsStack = new StackPanel { Margin = new Thickness(0, 0, 0, 14) };
        resultsStack.Children.Add(_searchResultsPanel);
        resultsStack.Children.Add(_loadMoreBtn);
        stack.Children.Add(resultsStack);

        return stack;
    }

    private void UpdateClearButtonState()
    {
        if (_clearSearchBtn is null) return;
        _clearSearchBtn.IsEnabled = !string.IsNullOrWhiteSpace(_searchBox.Text)
            || !string.IsNullOrWhiteSpace(_searchCollectionBox.Text);
    }

    private void ClearKnowledgeFilters()
    {
        _searchBox.Text = string.Empty;
        _searchCollectionBox.Text = string.Empty;
        UpdateClearButtonState();
        _ = LoadKnowledgeAsync(reset: true);
    }

    private void ScheduleKnowledgeSearch()
    {
        UpdateClearButtonState();
        if (_activeTab == "knowledge")
        {
            _ = LoadKnowledgeAsync(reset: true, debounce: true);
        }
    }

    private Task RefreshKnowledgeOnOpenAsync() => LoadKnowledgeAsync(reset: true);

    private async Task LoadKnowledgeAsync(bool reset, bool debounce = false)
    {
        if (_disposed || (!reset && (_searchRequest is not null || _nextKnowledgeOffset is null)))
        {
            return;
        }

        var seq = ++_knowledgeRequestSeq;
        _searchRequest?.Cancel();
        using var request = CancellationTokenSource.CreateLinkedTokenSource(_lifetimeCts.Token);
        _searchRequest = request;

        var query = _searchBox.Text.Trim();
        var collection = _searchCollectionBox.Text.Trim();
        var mode = _searchMode;
        var offset = reset ? 0 : _nextKnowledgeOffset!.Value;

        if (reset)
        {
            _nextKnowledgeOffset = null;
            _loadMoreBtn.Visibility = Visibility.Collapsed;
            _searchMetaText.Text = query.Length == 0 ? "Loading notes..." : "Searching...";
        }
        else
        {
            _loadMoreBtn.IsEnabled = false;
            _loadMoreBtn.Content = "Loading...";
        }

        try
        {
            if (debounce)
            {
                var delay = query.Length == 0 || mode == "keyword" ? 200 : 500;
                await Task.Delay(delay, request.Token);
            }

            var res = await _client.SearchAsync(
                query,
                mode,
                collection,
                KnowledgePageSize,
                offset,
                request.Token);

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed || seq != _knowledgeRequestSeq) return;
                _loadMoreBtn.IsEnabled = true;
                _loadMoreBtn.Content = "Load more";

                if (!res.Succeeded)
                {
                    if (reset)
                    {
                        CollapseKnowledgeNote();
                        _loadedNotes.Clear();
                        _nextKnowledgeOffset = null;
                        _totalKnowledgeCount = 0;
                        _searchResultsPanel.Children.Clear();
                        _loadMoreBtn.Visibility = Visibility.Collapsed;
                    }

                    var errText = res.ErrorMessage ?? string.Empty;
                    if (errText.Contains("does not exist", StringComparison.OrdinalIgnoreCase)
                        || errText.Contains("no AKB database", StringComparison.OrdinalIgnoreCase))
                    {
                        _searchMetaText.Text = "0 notes";
                        _searchResultsPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Book,
                            "No notes yet",
                            "Add an item in Inbox to start building your knowledge base."));
                    }
                    else
                    {
                        _searchMetaText.Text = string.Empty;
                        _searchResultsPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Alert,
                            "Notes unavailable",
                            string.IsNullOrWhiteSpace(errText) ? "Could not load your notes." : errText));
                    }
                    return;
                }

                var page = AkbJsonParsers.ParseSearchPage(res.Stdout);
                if (reset)
                {
                    CollapseKnowledgeNote();
                    _loadedNotes.Clear();
                    _searchResultsPanel.Children.Clear();
                }

                _loadedNotes.AddRange(page.Results);
                _totalKnowledgeCount = page.Total;
                _nextKnowledgeOffset = page.NextOffset;

                if (string.IsNullOrEmpty(query))
                {
                    var scopeNote = string.IsNullOrEmpty(collection) ? string.Empty : $" in {collection}";
                    _searchMetaText.Text = _totalKnowledgeCount == 0
                        ? $"0 notes{scopeNote}"
                        : (_loadedNotes.Count < _totalKnowledgeCount
                            ? $"Showing {_loadedNotes.Count} of {_totalKnowledgeCount} notes{scopeNote} (newest first)"
                            : $"{_totalKnowledgeCount} note{(_totalKnowledgeCount == 1 ? "" : "s")}{scopeNote} (newest first)");
                }
                else
                {
                    var modeLabel = mode == "semantic" ? "Meaning" : (mode == "hybrid" ? "Hybrid" : "Keyword");
                    _searchMetaText.Text = _totalKnowledgeCount == 1
                        ? $"1 result ({modeLabel})"
                        : (_loadedNotes.Count < _totalKnowledgeCount
                            ? $"Showing {_loadedNotes.Count} of {_totalKnowledgeCount} results ({modeLabel})"
                            : $"{_totalKnowledgeCount} results ({modeLabel})");
                }

                if (_loadedNotes.Count == 0)
                {
                    _loadMoreBtn.Visibility = Visibility.Collapsed;
                    if (string.IsNullOrEmpty(query) && string.IsNullOrEmpty(collection))
                    {
                        _searchResultsPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Book,
                            "No notes yet",
                            "Add an item in Inbox to start building your knowledge base."));
                    }
                    else
                    {
                        _searchResultsPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Search,
                            "No matches found",
                            "Try fewer words, another mode, or clear the collection filter."));
                    }
                    return;
                }

                foreach (var hit in page.Results)
                {
                    _searchResultsPanel.Children.Add(BuildKnowledgeResultCard(hit));
                }

                _loadMoreBtn.Visibility = _nextKnowledgeOffset is not null
                    ? Visibility.Visible
                    : Visibility.Collapsed;
            });
        }
        catch (OperationCanceledException) when (request.IsCancellationRequested)
        {
        }
        finally
        {
            if (ReferenceEquals(_searchRequest, request))
            {
                _searchRequest = null;
            }
        }
    }

    private Border BuildKnowledgeResultCard(AkbSearchHit hit)
    {
        var header = new StackPanel();
        var title = new TextBlock
        {
            Text = hit.Title,
            FontSize = 14,
            FontWeight = FontWeights.SemiBold,
            TextWrapping = TextWrapping.Wrap,
            VerticalAlignment = VerticalAlignment.Center,
        };
        title.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Ink);
        header.Children.Add(title);

        var metaBadges = new WrapPanel { Margin = new Thickness(0, 5, 0, 5) };
        metaBadges.Children.Add(AkbTheme.CreateChip(hit.Category, AkbTheme.Accent));
        metaBadges.Children.Add(AkbTheme.CreateChip(hit.Platform));
        if (!string.IsNullOrWhiteSpace(hit.SavedOn))
        {
            metaBadges.Children.Add(AkbTheme.CreateChip(hit.SavedOn));
        }
        header.Children.Add(metaBadges);

        if (!string.IsNullOrWhiteSpace(hit.Snippet))
        {
            header.Children.Add(AkbTheme.CreateBody(hit.Snippet, muted: true, size: 12));
        }

        var detailPanel = new StackPanel { Margin = new Thickness(0, 10, 0, 0) };
        var expander = new Expander
        {
            Header = header,
            Content = detailPanel,
            HorizontalContentAlignment = HorizontalAlignment.Stretch,
        };
        expander.SetResourceReference(Control.ForegroundProperty, AkbTheme.Muted);
        System.Windows.Automation.AutomationProperties.SetName(expander, hit.Title);
        expander.Expanded += (_, e) =>
        {
            if (!ReferenceEquals(e.OriginalSource, expander)) return;
            CollapseKnowledgeNote();
            _expandedNote = expander;
            _ = LoadKnowledgeDetailAsync(hit.SourceId, detailPanel);
        };
        expander.Collapsed += (_, e) =>
        {
            if (!ReferenceEquals(e.OriginalSource, expander)) return;
            if (ReferenceEquals(_expandedNote, expander)) CollapseKnowledgeNote();
            detailPanel.Children.Clear();
        };

        var card = AkbTheme.CreateCard(expander, new Thickness(16, 12, 16, 12), AkbTheme.Surface, radius: 14);
        card.Margin = new Thickness(0, 0, 0, 8);
        return card;
    }

    private void CollapseKnowledgeNote()
    {
        var note = _expandedNote;
        _expandedNote = null;
        _noteRequest?.Cancel();
        _noteRequest = null;
        if (note is not null) note.IsExpanded = false;
    }

    private async Task LoadKnowledgeDetailAsync(string sourceId, StackPanel detailPanel)
    {
        if (_disposed) return;
        using var request = CancellationTokenSource.CreateLinkedTokenSource(_lifetimeCts.Token);
        _noteRequest = request;
        detailPanel.Children.Add(AkbTheme.CreateBody("Loading note...", muted: true));

        try
        {
            var getTask = _client.GetKnowledgeAsync(sourceId, request.Token);
            var evTask = _client.GetEvidenceAsync(sourceId, request.Token);
            var visTask = _client.ListVisualsAsync(sourceId, request.Token);
            await Task.WhenAll(getTask, evTask, visTask);

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed || !ReferenceEquals(_noteRequest, request)) return;
                detailPanel.Children.Clear();
                if (!getTask.Result.Succeeded)
                {
                    detailPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Could not open note",
                        getTask.Result.ErrorMessage ?? "Note details are unavailable."));
                    return;
                }

                var detail = AkbJsonParsers.ParseKnowledgeDetail(
                    getTask.Result.Stdout,
                    evTask.Result.Succeeded ? evTask.Result.Stdout : null);

                var badges = new WrapPanel { Margin = new Thickness(0, 8, 0, 10) };
                badges.Children.Add(AkbTheme.CreateBadge(detail.Category, BadgeTone.Accent, showDot: false));
                badges.Children.Add(AkbTheme.CreateBadge(detail.Platform, BadgeTone.Neutral, showDot: false));
                if (!string.IsNullOrWhiteSpace(detail.SavedOn))
                {
                    badges.Children.Add(AkbTheme.CreateBadge(detail.SavedOn, BadgeTone.Neutral, showDot: false));
                }
                foreach (var tag in detail.Tags.Take(6))
                {
                    badges.Children.Add(AkbTheme.CreateChip(tag));
                }
                var trustBadge = AkbTheme.CreateBadge("Read-only source data", BadgeTone.Neutral, showDot: false);
                trustBadge.ToolTip = "Imported text and prompts are shown as plain data and never run.";
                badges.Children.Add(trustBadge);
                detailPanel.Children.Add(badges);

                // Source info (creator, URL, original filename) — only shown if present
                if (!string.IsNullOrWhiteSpace(detail.Creator)
                    || !string.IsNullOrWhiteSpace(detail.Url)
                    || !string.IsNullOrWhiteSpace(detail.ImportedFilename))
                {
                    var srcStack = new StackPanel { Margin = new Thickness(0, 0, 0, 10) };
                    if (!string.IsNullOrWhiteSpace(detail.Creator))
                    {
                        srcStack.Children.Add(AkbTheme.CreateBody($"Creator: {detail.Creator}", muted: true, size: 11.5));
                    }
                    if (!string.IsNullOrWhiteSpace(detail.Url))
                    {
                        srcStack.Children.Add(AkbTheme.CreateBody($"Source: {detail.Url}", muted: true, size: 11.5));
                    }
                    if (!string.IsNullOrWhiteSpace(detail.ImportedFilename))
                    {
                        srcStack.Children.Add(AkbTheme.CreateBody($"File: {detail.ImportedFilename}", muted: true, size: 11.5));
                    }
                    detailPanel.Children.Add(srcStack);
                }

                // Manually imported description, text content, or image preview
                if (!string.IsNullOrWhiteSpace(detail.ImportedDescription))
                {
                    var desc = AkbTheme.CreateBody(detail.ImportedDescription, muted: true, size: 12);
                    desc.Margin = new Thickness(0, 0, 0, 8);
                    detailPanel.Children.Add(desc);
                }

                if (!string.IsNullOrWhiteSpace(detail.ImportedText))
                {
                    var textBox = new TextBox
                    {
                        Text = detail.ImportedText,
                        IsReadOnly = true,
                        TextWrapping = TextWrapping.Wrap,
                        FontSize = 12.5,
                        BorderThickness = new Thickness(0),
                        Background = System.Windows.Media.Brushes.Transparent,
                    };
                    textBox.SetResourceReference(Control.ForegroundProperty, AkbTheme.Text);
                    var contentCard = AkbTheme.CreateCard(textBox, new Thickness(14, 12, 14, 12), AkbTheme.Panel, radius: 12);
                    contentCard.Margin = new Thickness(0, 0, 0, 12);
                    detailPanel.Children.Add(contentCard);
                }
                else if (detail.ImportedKind == "image"
                    && !string.IsNullOrWhiteSpace(detail.ImportedFilePath)
                    && File.Exists(detail.ImportedFilePath))
                {
                    var imgPreview = TryCreateImagePreview(detail.ImportedFilePath, 420, 260);
                    if (imgPreview is not null)
                    {
                        var imgCard = AkbTheme.CreateCard(imgPreview, new Thickness(10), AkbTheme.Panel, radius: 12);
                        imgCard.HorizontalAlignment = HorizontalAlignment.Left;
                        imgCard.Margin = new Thickness(0, 0, 0, 12);
                        detailPanel.Children.Add(imgCard);
                    }
                }

                // Summary (synthesis overview or extracted summary)
                if (!string.IsNullOrWhiteSpace(detail.SummaryText))
                {
                    detailPanel.Children.Add(AkbTheme.CreateSectionTitle("Summary"));
                    var sum = AkbTheme.CreateBody(detail.SummaryText, muted: false, size: 12.5);
                    sum.Margin = new Thickness(0, 0, 0, 12);
                    detailPanel.Children.Add(sum);
                }

                AddBulletSection(detailPanel, "Key takeaways", detail.Takeaways);
                AddBulletSection(detailPanel, "How to apply", detail.Applications);
                AddBulletSection(detailPanel, "Recommendations", detail.Recommendations);
                AddBulletSection(detailPanel, "Concepts and claims", detail.ConceptsAndClaims);
                AddBulletSection(detailPanel, "Prompts and code", detail.PromptsAndCode);
                AddBulletSection(detailPanel, "Suggestions from AKB (not from source)", detail.Suggestions);

                if (detail.Observations.Count > 0)
                {
                    var obsStack = new StackPanel();
                    foreach (var obs in detail.Observations)
                    {
                        var row = AkbTheme.CreateBody("•  " + obs, muted: true, size: 11.5);
                        row.Margin = new Thickness(0, 0, 0, 5);
                        obsStack.Children.Add(row);
                    }
                    var obsExp = AkbTheme.CreateExpander($"Frame descriptions, unverified ({detail.Observations.Count})", obsStack, expanded: false);
                    obsExp.Margin = new Thickness(0, 10, 0, 0);
                    detailPanel.Children.Add(obsExp);
                }

                // Associated resources
                if (detail.Resources.Count > 0)
                {
                    var hdr = AkbTheme.CreateSectionTitle($"Resources ({detail.Resources.Count})");
                    hdr.Margin = new Thickness(0, 12, 0, 6);
                    detailPanel.Children.Add(hdr);
                    foreach (var r in detail.Resources)
                    {
                        var rRow = new StackPanel();
                        var line = new WrapPanel();
                        line.Children.Add(AkbTheme.CreateChip(r.Kind, AkbTheme.Accent));
                        var name = AkbTheme.CreateBody(r.Title, size: 12);
                        name.VerticalAlignment = VerticalAlignment.Center;
                        line.Children.Add(name);
                        if (!string.IsNullOrWhiteSpace(r.Status))
                        {
                            var st = AkbTheme.CreateChip(r.Status);
                            st.Margin = new Thickness(8, 0, 0, 0);
                            line.Children.Add(st);
                        }
                        rRow.Children.Add(line);
                        if (!string.IsNullOrWhiteSpace(r.Location))
                        {
                            rRow.Children.Add(AkbTheme.CreateBody(r.Location, muted: true, size: 11));
                        }
                        var rCard = AkbTheme.CreateCard(rRow, new Thickness(12, 8, 12, 8), AkbTheme.Panel, radius: 12);
                        rCard.Margin = new Thickness(0, 0, 0, 6);
                        detailPanel.Children.Add(rCard);
                    }
                }

                // Supporting evidence quotes (skip repeating identical manual text when already shown above)
                var hasNonDuplicateEvidence = detail.EvidenceExcerpts.Count > 0
                    && (string.IsNullOrWhiteSpace(detail.ImportedText)
                        || detail.EvidenceExcerpts.Count > 1
                        || !detail.EvidenceExcerpts[0].Contains(detail.ImportedText, StringComparison.Ordinal));
                if (hasNonDuplicateEvidence)
                {
                    var evStack = new StackPanel();
                    foreach (var ex in detail.EvidenceExcerpts.Take(8))
                    {
                        var quoteCard = AkbTheme.CreateCard(
                            AkbTheme.CreateBody(ex, muted: true, size: 11.5),
                            new Thickness(12, 8, 12, 8),
                            AkbTheme.Surface,
                            radius: 12);
                        quoteCard.Margin = new Thickness(0, 0, 0, 6);
                        evStack.Children.Add(quoteCard);
                    }
                    var exp = AkbTheme.CreateExpander($"Supporting evidence ({detail.EvidenceExcerpts.Count})", evStack, expanded: true);
                    exp.Margin = new Thickness(0, 12, 0, 0);
                    detailPanel.Children.Add(exp);
                }

                // Retained visual frames (prefer visuals returned in akb get, fallback to visuals list)
                var visuals = detail.Visuals.Count > 0
                    ? detail.Visuals
                    : (visTask.Result.Succeeded ? AkbJsonParsers.ParseVisuals(visTask.Result.Stdout) : []);
                if (visuals.Count > 0)
                {
                    var hdr = AkbTheme.CreateSectionTitle($"Visuals ({visuals.Count})");
                    hdr.Margin = new Thickness(0, 14, 0, 8);
                    detailPanel.Children.Add(hdr);
                    var wrap = new WrapPanel();
                    foreach (var vis in visuals.Take(6))
                    {
                        var vStack = new StackPanel { Width = 180 };
                        if (!string.IsNullOrWhiteSpace(vis.Path) && File.Exists(vis.Path))
                        {
                            var img = TryCreateImagePreview(vis.Path, 180, 120);
                            if (img is not null)
                            {
                                img.Margin = new Thickness(0, 0, 0, 6);
                                vStack.Children.Add(img);
                            }
                            else
                            {
                                vStack.Children.Add(AkbTheme.CreateBody("Preview unavailable", muted: true, size: 11));
                            }
                        }
                        vStack.Children.Add(AkbTheme.CreateBody(vis.Label, size: 11.5));
                        vStack.Children.Add(AkbTheme.CreateBody(vis.Status, muted: true, size: 11));
                        var frameCard = AkbTheme.CreateCard(vStack, new Thickness(10), AkbTheme.Panel, radius: 12);
                        frameCard.Margin = new Thickness(0, 0, 8, 8);
                        wrap.Children.Add(frameCard);
                    }
                    detailPanel.Children.Add(wrap);
                }

                // Limitations (if any)
                if (detail.Limitations.Count > 0)
                {
                    var limStack = new StackPanel();
                    foreach (var lim in detail.Limitations)
                    {
                        var row = AkbTheme.CreateBody("•  " + lim, muted: true, size: 11.5);
                        row.Margin = new Thickness(0, 0, 0, 5);
                        limStack.Children.Add(row);
                    }
                    var limExp = AkbTheme.CreateExpander($"Notes on this source ({detail.Limitations.Count})", limStack, expanded: false);
                    limExp.Margin = new Thickness(0, 10, 0, 0);
                    detailPanel.Children.Add(limExp);
                }

                // Fallback only if a record genuinely has no stored content yet
                var hasAnyContent = !string.IsNullOrWhiteSpace(detail.ImportedText)
                    || !string.IsNullOrWhiteSpace(detail.ImportedDescription)
                    || !string.IsNullOrWhiteSpace(detail.ImportedFilePath)
                    || !string.IsNullOrWhiteSpace(detail.SummaryText)
                    || detail.Takeaways.Count > 0
                    || detail.Applications.Count > 0
                    || detail.Recommendations.Count > 0
                    || detail.ConceptsAndClaims.Count > 0
                    || detail.PromptsAndCode.Count > 0
                    || detail.Suggestions.Count > 0
                    || detail.Resources.Count > 0
                    || visuals.Count > 0
                    || detail.EvidenceExcerpts.Count > 0;
                if (!hasAnyContent)
                {
                    detailPanel.Children.Add(AkbTheme.CreateBody("No extracted content is stored for this item yet.", muted: true, size: 12));
                }
            });
        }
        catch (OperationCanceledException) when (request.IsCancellationRequested)
        {
        }
        finally
        {
            if (ReferenceEquals(_noteRequest, request))
            {
                _noteRequest = null;
            }
        }
    }

    private static void AddBulletSection(StackPanel target, string title, IReadOnlyList<string> items)
    {
        if (items.Count == 0) return;
        var hdr = AkbTheme.CreateSectionTitle(title);
        hdr.Margin = new Thickness(0, 10, 0, 6);
        target.Children.Add(hdr);
        foreach (var item in items)
        {
            var row = AkbTheme.CreateBody("•  " + item, size: 12);
            row.Margin = new Thickness(4, 0, 0, 5);
            target.Children.Add(row);
        }
    }

    private static Image? TryCreateImagePreview(string filePath, int decodeWidth, double maxHeight)
    {
        try
        {
            var bmp = new BitmapImage();
            bmp.BeginInit();
            bmp.CacheOption = BitmapCacheOption.OnLoad;
            bmp.DecodePixelWidth = decodeWidth;
            bmp.UriSource = new Uri(filePath, UriKind.Absolute);
            bmp.EndInit();
            bmp.Freeze();
            return new Image { Source = bmp, MaxHeight = maxHeight };
        }
        catch
        {
            return null;
        }
    }

    #endregion

    #region 4. Collections & Resources

    private FrameworkElement BuildCollectionsView()
    {
        var stack = new StackPanel();

        var colBody = new StackPanel();
        colBody.Children.Add(AkbTheme.CreateSectionHeader("Collections", iconPath: AkbIcons.Layers));
        _collectionsPanel = new WrapPanel();
        colBody.Children.Add(_collectionsPanel);
        var colCard = AkbTheme.CreateCard(colBody);
        colCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(colCard);

        var resBody = new StackPanel();
        resBody.Children.Add(AkbTheme.CreateSectionHeader(
            "Resources",
            "Prompts, skills, repositories, and tools from your saved items.",
            AkbIcons.Book));
        _resourcesPanel = new StackPanel();
        resBody.Children.Add(_resourcesPanel);
        stack.Children.Add(AkbTheme.CreateCard(resBody));

        return stack;
    }

    private async Task RefreshCollectionsAsync()
    {
        if (_disposed) return;
        try
        {
            var colTask = _client.ListCollectionsAsync(_lifetimeCts.Token);
            var resTask = _client.ListResourcesAsync(_lifetimeCts.Token);
            await Task.WhenAll(colTask, resTask).ConfigureAwait(false);

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                _collectionsPanel.Children.Clear();
                if (colTask.Result.Succeeded)
                {
                    var items = AkbJsonParsers.ParseCollections(colTask.Result.Stdout);
                    if (items.Count == 0)
                    {
                        _collectionsPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Layers,
                            "No collections yet",
                            "Add a collection name in Inbox when saving an item."));
                    }
                    else
                    {
                        foreach (var item in items)
                        {
                            var body = new StackPanel();
                            var name = new TextBlock
                            {
                                Text = item.Name,
                                FontSize = 14,
                                FontWeight = FontWeights.SemiBold,
                                TextWrapping = TextWrapping.Wrap,
                            };
                            name.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Ink);
                            body.Children.Add(name);

                            if (!string.IsNullOrWhiteSpace(item.Description))
                            {
                                var desc = AkbTheme.CreateBody(item.Description, muted: true, size: 11.5);
                                desc.Margin = new Thickness(0, 3, 0, 8);
                                body.Children.Add(desc);
                            }

                            var counts = new WrapPanel { Margin = new Thickness(0, 6, 0, 8) };
                            counts.Children.Add(AkbTheme.CreateChip($"{item.KnowledgeCount} notes", AkbTheme.Accent));
                            counts.Children.Add(AkbTheme.CreateChip($"{item.SourceCount} sources"));
                            counts.Children.Add(AkbTheme.CreateChip($"{item.ResourceCount} resources"));
                            body.Children.Add(counts);

                            var colName = item.Name;
                            body.Children.Add(AkbTheme.CreateButton("Search collection", (_, _) =>
                            {
                                _searchCollectionBox.Text = colName;
                                SelectTab("knowledge");
                            }, iconPath: AkbIcons.Search));

                            var card = AkbTheme.CreateCard(body, new Thickness(16, 14, 16, 14), AkbTheme.Panel, radius: 14);
                            card.Width = 280;
                            card.Margin = new Thickness(0, 0, 10, 10);
                            _collectionsPanel.Children.Add(card);
                        }
                    }
                }
                else
                {
                    _collectionsPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Collections unavailable",
                        colTask.Result.ErrorMessage ?? "Could not load collections."));
                }

                _resourcesPanel.Children.Clear();
                if (resTask.Result.Succeeded)
                {
                    var resItems = AkbJsonParsers.ParseResources(resTask.Result.Stdout);
                    if (resItems.Count == 0)
                    {
                        _resourcesPanel.Children.Add(AkbTheme.CreateEmptyState(
                            AkbIcons.Book,
                            "No resources yet",
                            "Prompts, tools, and repositories found in your notes appear here."));
                    }
                    else
                    {
                        foreach (var r in resItems.Take(40))
                        {
                            var row = new DockPanel();
                            var statusBadge = AkbTheme.CreateBadge(r.Status, BadgeTone.Neutral, showDot: false);
                            statusBadge.Margin = new Thickness(8, 0, 0, 0);
                            DockPanel.SetDock(statusBadge, Dock.Right);
                            row.Children.Add(statusBadge);

                            var left = new StackPanel();
                            var titleLine = new WrapPanel();
                            titleLine.Children.Add(AkbTheme.CreateChip(r.Kind, AkbTheme.Accent));
                            var rTitle = AkbTheme.CreateBody(r.Title, size: 12.5);
                            rTitle.VerticalAlignment = VerticalAlignment.Center;
                            titleLine.Children.Add(rTitle);
                            left.Children.Add(titleLine);

                            if (!string.IsNullOrWhiteSpace(r.Location))
                            {
                                left.Children.Add(AkbTheme.CreateBody(r.Location, muted: true, size: 11));
                            }
                            row.Children.Add(left);

                            var rCard = AkbTheme.CreateCard(row, new Thickness(14, 10, 14, 10), AkbTheme.Panel, radius: 12);
                            rCard.Margin = new Thickness(0, 0, 0, 6);
                            _resourcesPanel.Children.Add(rCard);
                        }
                    }
                }
                else
                {
                    _resourcesPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Resources unavailable",
                        resTask.Result.ErrorMessage ?? "Could not load resources."));
                }
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    #endregion

    #region 5. Intelligence

    private FrameworkElement BuildIntelligenceView()
    {
        var body = new StackPanel();
        body.Children.Add(AkbTheme.CreateSectionHeader("Intelligence", iconPath: AkbIcons.Spark));
        _intelligencePanel = new StackPanel();
        body.Children.Add(_intelligencePanel);
        return AkbTheme.CreateCard(body);
    }

    private async Task RefreshIntelligenceAsync()
    {
        if (_disposed) return;
        try
        {
            var stTask = _client.GetProvidersStatusAsync(_lifetimeCts.Token);
            var rtTask = _client.GetProvidersRuntimeAsync(_lifetimeCts.Token);
            await Task.WhenAll(stTask, rtTask).ConfigureAwait(false);

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                _intelligencePanel.Children.Clear();
                if (!stTask.Result.Succeeded)
                {
                    _intelligencePanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Provider status unavailable",
                        stTask.Result.ErrorMessage ?? "Check your connection in Settings."));
                    return;
                }

                var summary = AkbJsonParsers.ParseProviders(
                    stTask.Result.Stdout,
                    rtTask.Result.Succeeded ? rtTask.Result.Stdout : null);

                var (modeLabel, modeSummary) = summary.Mode switch
                {
                    "fully_local" => ("Local only", "All AI processing runs locally through Ollama. Nothing is sent to external AI services."),
                    "hybrid" => ("Hybrid", "Uses local Ollama and your chosen cloud provider for selected tasks."),
                    "fully_external" => ("Cloud", "Uses your chosen cloud provider without requiring local Ollama."),
                    _ => (summary.Mode, "Active processing mode."),
                };

                var modeBody = new StackPanel();
                var modeRow = new WrapPanel { Margin = new Thickness(0, 0, 0, 6) };
                modeRow.Children.Add(AkbTheme.CreateBadge(modeLabel, BadgeTone.Accent));
                modeRow.Children.Add(AkbTheme.CreateBadge(
                    summary.AllowExternal ? "Cloud AI: allowed" : "Cloud AI: off",
                    summary.AllowExternal ? BadgeTone.Accent : BadgeTone.Neutral));
                modeRow.Children.Add(AkbTheme.CreateBadge(
                    summary.AllowExternalImages ? "External images: allowed" : "External images: blocked",
                    BadgeTone.Neutral,
                    showDot: false));
                modeRow.Children.Add(AkbTheme.CreateBadge(
                    summary.AllowUnattendedExternal
                        ? $"Automatic cloud: {summary.UnattendedDailyLimit} reqs/day"
                        : "Automatic cloud: off",
                    summary.AllowUnattendedExternal ? BadgeTone.Accent : BadgeTone.Neutral));
                modeBody.Children.Add(modeRow);
                modeBody.Children.Add(AkbTheme.CreateBody(modeSummary, muted: true, size: 12));

                if (summary.AllowUnattendedExternal)
                {
                    var disc = AkbTheme.CreateBody(
                        "The daily request limit caps external dispatches per UTC day and is not a guaranteed monetary spending limit.",
                        muted: true,
                        size: 11);
                    disc.Margin = new Thickness(0, 6, 0, 0);
                    modeBody.Children.Add(disc);
                }

                var modeCard = AkbTheme.CreateCard(modeBody, new Thickness(16, 14, 16, 14), AkbTheme.Panel, radius: 14);
                modeCard.Margin = new Thickness(0, 0, 0, 14);
                _intelligencePanel.Children.Add(modeCard);

                _intelligencePanel.Children.Add(AkbTheme.CreateSectionTitle("Task models"));
                var routingGrid = new WrapPanel { Margin = new Thickness(0, 0, 0, 12) };
                foreach (var (opKey, friendlyOp) in new[]
                {
                    ("relevance", "Relevance"),
                    ("synthesis", "Synthesis"),
                    ("vision", "Visuals"),
                    ("reassessment", "Reassessment"),
                })
                {
                    summary.OperationProviders.TryGetValue(opKey, out var prov);
                    summary.OperationModels.TryGetValue(opKey, out var model);
                    var cardStack = new StackPanel();
                    cardStack.Children.Add(AkbTheme.CreateBody(friendlyOp, muted: true, size: 11.5));
                    var provLbl = new TextBlock
                    {
                        Text = FormatProviderName(prov ?? "ollama"),
                        FontSize = 14,
                        FontWeight = FontWeights.SemiBold,
                        Margin = new Thickness(0, 4, 0, 3),
                    };
                    provLbl.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Ink);
                    cardStack.Children.Add(provLbl);
                    cardStack.Children.Add(AkbTheme.CreateBody(
                        string.IsNullOrWhiteSpace(model) ? "Default model" : model,
                        muted: true,
                        size: 11.5));

                    var tile = AkbTheme.CreateCard(cardStack, new Thickness(14, 12, 14, 12), AkbTheme.Panel, radius: 14);
                    tile.Width = 200;
                    tile.Margin = new Thickness(0, 0, 10, 10);
                    routingGrid.Children.Add(tile);
                }
                _intelligencePanel.Children.Add(routingGrid);

                var advStack = new StackPanel();
                advStack.Children.Add(AkbTheme.CreateBody($"Fallback: {summary.Fallback}", muted: true, size: 11.5));
                if (summary.RuntimeNotes.Count > 0)
                {
                    foreach (var line in summary.RuntimeNotes)
                    {
                        advStack.Children.Add(AkbTheme.CreateBody("• " + line, muted: true, size: 11.5));
                    }
                }
                else
                {
                    advStack.Children.Add(AkbTheme.CreateBody("No active cooldowns.", muted: true, size: 11.5));
                }
                var hintRow = new WrapPanel { Margin = new Thickness(0, 8, 0, 0) };
                hintRow.Children.Add(AkbTheme.CreateButton("Copy provider setup command", (_, _) => CopyCommand("akb setup --only intelligence"), iconPath: AkbIcons.Copy));
                advStack.Children.Add(hintRow);
                _intelligencePanel.Children.Add(AkbTheme.CreateExpander("Diagnostics and provider setup", advStack, expanded: false));
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    private static string FormatProviderName(string providerId) => providerId switch
    {
        "ollama" => "Ollama (Local)",
        "claude-cli" => "Claude Code",
        "openai-api" => "OpenAI API",
        "anthropic-api" => "Anthropic API",
        "gemini-api" => "Gemini API",
        "codex-cli" => "Codex CLI (Experimental)",
        "antigravity-cli" => "Antigravity CLI (Experimental)",
        _ => providerId,
    };

    #endregion

    #region 6. Agents & Permissions

    private FrameworkElement BuildAgentsView()
    {
        var stack = new StackPanel();

        var agBody = new StackPanel();
        agBody.Children.Add(AkbTheme.CreateSectionHeader(
            "AI agents",
            "Connect Claude Code and Codex to your knowledge base.",
            AkbIcons.Shield));
        _agentsCardsPanel = new WrapPanel();
        agBody.Children.Add(_agentsCardsPanel);
        var agCard = AkbTheme.CreateCard(agBody);
        agCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(agCard);

        var permBody = new StackPanel();
        permBody.Children.Add(AkbTheme.CreateSectionHeader(
            "Agent permissions",
            "What connected agents can read or submit. Change profiles from your terminal.",
            AkbIcons.Sliders));
        _permissionsPanel = new StackPanel();
        permBody.Children.Add(_permissionsPanel);
        stack.Children.Add(AkbTheme.CreateCard(permBody));

        return stack;
    }

    private async Task RefreshAgentsAsync()
    {
        if (_disposed) return;
        try
        {
            var detectTask = _client.DetectAgentsAsync(_lifetimeCts.Token);
            var permTask = _client.GetPermissionsShowAsync(_lifetimeCts.Token);
            var claudeTask = _client.GetAgentStatusAsync("claude-code", _lifetimeCts.Token);
            var codexTask = _client.GetAgentStatusAsync("codex", _lifetimeCts.Token);
            await Task.WhenAll(detectTask, permTask, claudeTask, codexTask).ConfigureAwait(false);

            var detectedMap = detectTask.Result.Succeeded
                ? AkbJsonParsers.ParseDetectedAgents(detectTask.Result.Stdout)
                : new Dictionary<string, AkbDetectedAgent>();

            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                _agentsCardsPanel.Children.Clear();

                foreach (var (clientId, friendlyName, statusTask) in new[]
                {
                    ("claude-code", "Claude Code", claudeTask),
                    ("codex", "OpenAI Codex", codexTask),
                })
                {
                    detectedMap.TryGetValue(clientId, out var det);
                    var isAppInstalled = det?.Detected == true;
                    var versionText = det?.Version ?? string.Empty;

                    AkbAgentStatusItem? st = statusTask.Result.Succeeded
                        ? AkbJsonParsers.ParseAgentStatus(statusTask.Result.Stdout, clientId)
                        : null;
                    var isIntegrated = st?.Installed == true;

                    var cardStack = new StackPanel();
                    var titleBlock = new TextBlock
                    {
                        Text = friendlyName,
                        FontSize = 15,
                        FontWeight = FontWeights.SemiBold,
                    };
                    titleBlock.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Ink);
                    cardStack.Children.Add(titleBlock);

                    if (isAppInstalled && !string.IsNullOrWhiteSpace(versionText))
                    {
                        cardStack.Children.Add(AkbTheme.CreateBody($"Version {versionText}", muted: true, size: 11.5));
                    }

                    var statusRow = new WrapPanel { Margin = new Thickness(0, 10, 0, 6) };
                    statusRow.Children.Add(AkbTheme.CreateBadge(
                        isAppInstalled ? "App: installed" : "App: not installed",
                        isAppInstalled ? BadgeTone.Accent : BadgeTone.Neutral));
                    statusRow.Children.Add(AkbTheme.CreateBadge(
                        isIntegrated ? "AKB: connected" : "AKB: not connected",
                        isIntegrated ? BadgeTone.Accent : BadgeTone.Neutral));
                    cardStack.Children.Add(statusRow);

                    if (st is not null)
                    {
                        var compRow = new WrapPanel { Margin = new Thickness(0, 4, 0, 8) };
                        compRow.Children.Add(AkbTheme.CreateChip(st.SkillExists ? "Skill installed" : "Skill missing", st.SkillExists ? AkbTheme.Accent : null));
                        compRow.Children.Add(AkbTheme.CreateChip(st.McpEntryExists ? "MCP connected" : "MCP missing", st.McpEntryExists ? AkbTheme.Accent : null));
                        cardStack.Children.Add(compRow);
                    }

                    var installCmd = $"akb agents install {clientId} --scope user --yes";
                    var actionBtn = AkbTheme.CreateButton(
                        isIntegrated ? "Copy reinstall command" : "Copy setup command",
                        (_, _) => CopyCommand(installCmd),
                        primary: !isIntegrated && isAppInstalled,
                        iconPath: AkbIcons.Copy,
                        tooltip: installCmd);
                    cardStack.Children.Add(actionBtn);

                    var card = AkbTheme.CreateCard(cardStack, new Thickness(16, 14, 16, 14), AkbTheme.Panel, radius: 14);
                    card.Width = 340;
                    card.Margin = new Thickness(0, 0, 12, 10);
                    _agentsCardsPanel.Children.Add(card);
                }

                _permissionsPanel.Children.Clear();
                if (permTask.Result.Succeeded)
                {
                    var p = AkbJsonParsers.ParsePermissions(permTask.Result.Stdout);
                    var badgeRow = new WrapPanel { Margin = new Thickness(0, 0, 0, 8) };
                    badgeRow.Children.Add(AkbTheme.CreateBadge(
                        $"Profile: {FormatProfileName(p.Profile)}",
                        p.Enabled ? BadgeTone.Accent : BadgeTone.Neutral));
                    badgeRow.Children.Add(AkbTheme.CreateBadge(
                        p.Enabled ? "Active" : "Disabled",
                        p.Enabled ? BadgeTone.Accent : BadgeTone.Neutral));
                    if (p.ProfileOutdated)
                    {
                        badgeRow.Children.Add(AkbTheme.CreateBadge("Update available", BadgeTone.Danger));
                    }
                    _permissionsPanel.Children.Add(badgeRow);

                    if (p.Permissions.Count > 0)
                    {
                        var grantsWrap = new WrapPanel { Margin = new Thickness(0, 0, 0, 10) };
                        foreach (var perm in p.Permissions)
                        {
                            grantsWrap.Children.Add(AkbTheme.CreateChip(perm));
                        }
                        _permissionsPanel.Children.Add(grantsWrap);
                    }
                    else
                    {
                        var emptyPerm = AkbTheme.CreateBody(
                            "Connected agents cannot read or change your knowledge base until you enable a profile.",
                            muted: true,
                            size: 12);
                        emptyPerm.Margin = new Thickness(0, 0, 0, 10);
                        _permissionsPanel.Children.Add(emptyPerm);
                    }

                    var cmdsStack = new StackPanel();
                    cmdsStack.Children.Add(AkbTheme.CreateBody("Run a command in your terminal to change agent permissions:", muted: true, size: 11.5));
                    var btnRow = new WrapPanel { Margin = new Thickness(0, 8, 0, 0) };
                    btnRow.Children.Add(AkbTheme.CreateButton("Copy read-only command", (_, _) => CopyCommand("akb permissions profile read-only --yes"), iconPath: AkbIcons.Copy));
                    btnRow.Children.Add(AkbTheme.CreateButton("Copy editor command", (_, _) => CopyCommand("akb permissions profile knowledge-editor --yes"), iconPath: AkbIcons.Copy));
                    cmdsStack.Children.Add(btnRow);
                    _permissionsPanel.Children.Add(AkbTheme.CreateExpander("Change permissions", cmdsStack, expanded: !p.Enabled));
                }
                else
                {
                    _permissionsPanel.Children.Add(AkbTheme.CreateEmptyState(
                        AkbIcons.Alert,
                        "Permissions unavailable",
                        permTask.Result.ErrorMessage ?? "Could not read your permission policy."));
                }
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
    }

    private static string FormatProfileName(string profile) => profile switch
    {
        "read-only" => "Read-only",
        "knowledge-editor" => "Knowledge editor",
        "custom" => "Custom",
        "disabled" => "Disabled",
        _ => profile,
    };

    private void CopyCommand(string command)
    {
        try
        {
            Clipboard.SetText(command);
            ShowToast($"Copied: {command}");
        }
        catch
        {
            ShowToast($"Run in terminal: {command}");
        }
    }

    #endregion

    #region 7. Settings

    private FrameworkElement BuildSettingsView()
    {
        var stack = new StackPanel();

        var connBody = new StackPanel();
        connBody.Children.Add(AkbTheme.CreateSectionHeader("Connection", iconPath: AkbIcons.Sliders));

        var browseExe = AkbTheme.CreateButton("Browse...", (_, _) => BrowseForExecutable(), iconPath: AkbIcons.Folder);
        var exeField = AkbTheme.CreateLabeledField(
            "AKB executable",
            "Auto-detect 'akb'",
            out _setExecutableBox,
            helpText: "Usually .venv\\Scripts\\akb.exe inside your AKB folder.",
            trailingAction: browseExe);
        exeField.MaxWidth = 640;
        exeField.HorizontalAlignment = HorizontalAlignment.Left;
        connBody.Children.Add(exeField);

        var browseCfg = AkbTheme.CreateButton("Browse...", (_, _) => BrowseForConfig(), iconPath: AkbIcons.Folder);
        var cfgField = AkbTheme.CreateLabeledField(
            "Configuration file",
            "Path to config.toml (optional)",
            out _setConfigBox,
            trailingAction: browseCfg);
        cfgField.MaxWidth = 640;
        cfgField.HorizontalAlignment = HorizontalAlignment.Left;
        connBody.Children.Add(cfgField);

        var searchPrefLbl = new TextBlock
        {
            Text = "Default search mode",
            FontSize = 12,
            FontWeight = FontWeights.Medium,
            Margin = new Thickness(2, 0, 0, 5),
        };
        searchPrefLbl.SetResourceReference(TextBlock.ForegroundProperty, AkbTheme.Text);
        connBody.Children.Add(searchPrefLbl);

        var searchModeBar = AkbTheme.CreateSegmentedSelector(
            [
                ("keyword", "Keyword", null),
                ("semantic", "Meaning", null),
                ("hybrid", "Hybrid", null),
            ],
            _setSearchMode,
            mode => _setSearchMode = mode,
            out _setSettingsSearchModeUi);
        searchModeBar.Margin = new Thickness(0, 0, 0, 14);
        connBody.Children.Add(searchModeBar);

        var actions = new WrapPanel();
        actions.Children.Add(AkbTheme.CreateButton("Save settings", (_, _) => SaveSettingsFromForm(), primary: true));
        actions.Children.Add(AkbTheme.CreateButton("Test connection", (_, _) => _ = TestConnectionAsync()));
        connBody.Children.Add(actions);

        _setFeedbackText = AkbTheme.CreateBody(string.Empty, size: 12);
        _setFeedbackBox = AkbTheme.CreateCard(_setFeedbackText, new Thickness(12, 8, 12, 8), AkbTheme.Panel, radius: 12);
        _setFeedbackBox.Margin = new Thickness(0, 10, 0, 0);
        _setFeedbackBox.Visibility = Visibility.Collapsed;
        connBody.Children.Add(_setFeedbackBox);

        var connCard = AkbTheme.CreateCard(connBody);
        connCard.Margin = new Thickness(0, 0, 0, 14);
        stack.Children.Add(connCard);

        var advBody = new StackPanel();
        var browseCap = AkbTheme.CreateButton("Browse...", (_, _) => BrowseForCaptureFolder(), iconPath: AkbIcons.Folder);
        var capField = AkbTheme.CreateLabeledField(
            "Capture folder",
            "Default from config.toml",
            out _setCaptureBox,
            trailingAction: browseCap);
        capField.MaxWidth = 640;
        capField.HorizontalAlignment = HorizontalAlignment.Left;
        advBody.Children.Add(capField);

        var pollField = AkbTheme.CreateLabeledField(
            "Refresh interval (seconds)",
            "5–60",
            out _setPollBox,
            initialText: "10");
        pollField.Width = 220;
        pollField.HorizontalAlignment = HorizontalAlignment.Left;
        advBody.Children.Add(pollField);

        advBody.Children.Add(AkbTheme.CreateDivider());
        advBody.Children.Add(AkbTheme.CreateBody(
            $"App settings are saved in {AkbBridgeSettings.DefaultPath}. Removing this app never deletes your AKB workspace, database, config file, or Obsidian vault.",
            muted: true,
            size: 11.5));

        stack.Children.Add(AkbTheme.CreateExpander("Advanced", advBody, expanded: false));
        return stack;
    }

    private void BrowseForExecutable()
    {
        var dlg = new OpenFileDialog
        {
            Title = "Select akb.exe",
            Filter = "Executable|akb.exe;*.exe|All files|*.*",
            CheckFileExists = true,
        };
        if (dlg.ShowDialog() == true) _setExecutableBox.Text = dlg.FileName;
    }

    private void BrowseForConfig()
    {
        var dlg = new OpenFileDialog
        {
            Title = "Select config.toml",
            Filter = "TOML files|*.toml|All files|*.*",
            CheckFileExists = true,
        };
        if (dlg.ShowDialog() == true) _setConfigBox.Text = dlg.FileName;
    }

    private void BrowseForCaptureFolder()
    {
        var dlg = new OpenFolderDialog
        {
            Title = "Select capture folder",
        };
        if (dlg.ShowDialog() == true) _setCaptureBox.Text = dlg.FolderName;
    }

    private Task LoadSettingsIntoFormAsync()
    {
        var s = _getSettings();
        return Dispatcher.InvokeAsync(() =>
        {
            if (_disposed) return;
            _setExecutableBox.Text = s.AkbExecutable;
            _setConfigBox.Text = s.ConfigPath;
            _setCaptureBox.Text = s.CaptureDirectory;
            _setSearchMode = s.DefaultSearchMode;
            _setSettingsSearchModeUi(_setSearchMode);
            _setPollBox.Text = s.PollSeconds.ToString();
        }).Task;
    }

    private void SaveSettingsFromForm()
    {
        var poll = int.TryParse(_setPollBox.Text?.Trim(), out var parsed) ? parsed : 10;
        var updated = AkbBridgeSettings.Normalize(new AkbBridgeSettings
        {
            AkbExecutable = _setExecutableBox.Text ?? string.Empty,
            ConfigPath = _setConfigBox.Text ?? string.Empty,
            CaptureDirectory = _setCaptureBox.Text ?? string.Empty,
            DefaultSearchMode = _setSearchMode,
            PollSeconds = poll,
        });

        try
        {
            _saveSettings(updated);
            _searchMode = updated.DefaultSearchMode;
            _setSearchModeUi(_searchMode);
            _pollTimer.Interval = TimeSpan.FromSeconds(Math.Clamp(updated.PollSeconds, 5, 60));
            ShowSettingsFeedback("Settings saved.", isError: false);
            _ = RefreshOverviewAsync(silent: true);
        }
        catch (Exception ex)
        {
            ShowSettingsFeedback($"Could not save settings: {ex.Message}", isError: true);
        }
    }

    private async Task TestConnectionAsync()
    {
        if (_disposed) return;
        ShowSettingsFeedback("Checking connection...", isError: false);
        var res = await _client.ValidateConfigAsync(_lifetimeCts.Token).ConfigureAwait(false);
        await Dispatcher.InvokeAsync(() =>
        {
            if (_disposed) return;
            if (res.Succeeded)
            {
                SetConnectionBadge("Connected", BadgeTone.Accent);
                ShowSettingsFeedback("Connected. Configuration is valid.", isError: false);
            }
            else
            {
                SetConnectionBadge("Offline", BadgeTone.Danger);
                ShowSettingsFeedback(res.ErrorMessage ?? "Connection failed. Check the executable and config paths.", isError: true);
            }
        });
    }

    private void ShowSettingsFeedback(string message, bool isError)
    {
        _setFeedbackText.Text = message;
        _setFeedbackBox.SetResourceReference(Border.BorderBrushProperty, isError ? AkbTheme.Danger : AkbTheme.Accent);
        _setFeedbackBox.Visibility = Visibility.Visible;
    }

    #endregion

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _pollTimer.Stop();
        _lifetimeCts.Cancel();
        _lifetimeCts.Dispose();
    }
}
