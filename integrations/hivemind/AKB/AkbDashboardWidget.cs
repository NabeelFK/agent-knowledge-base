using System.Windows;
using System.Windows.Controls;
using System.Windows.Threading;

namespace HiveMind.AKB;

/// <summary>
/// Compact HiveMind Home dashboard widget for AKB.
/// Stays idle when hidden and releases its timer and cancellation token on Dispose.
/// </summary>
public sealed class AkbDashboardWidget : UserControl, IDisposable
{
    private readonly AkbCliClient _client;
    private readonly Action _requestOpen;
    private readonly DispatcherTimer _timer;
    private readonly CancellationTokenSource _lifetimeCts = new();
    private readonly Border _stateBadgeHost;
    private readonly WrapPanel _metricsRow;
    private readonly TextBlock _summaryLine;
    private bool _refreshInFlight;
    private bool _disposed;

    public AkbDashboardWidget(AkbCliClient client, Action requestOpen)
    {
        _client = client;
        _requestOpen = requestOpen;

        var header = new DockPanel { Margin = new Thickness(0, 0, 0, 8) };
        _stateBadgeHost = new Border { VerticalAlignment = VerticalAlignment.Center };
        _stateBadgeHost.Child = AkbTheme.CreateBadge("Checking", BadgeTone.Neutral);
        DockPanel.SetDock(_stateBadgeHost, Dock.Right);
        header.Children.Add(_stateBadgeHost);

        var titleRow = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
        titleRow.Children.Add(new Border { Margin = new Thickness(0, 0, 8, 0), Child = AkbTheme.CreateIcon(AkbIcons.Book, 16, AkbTheme.Accent) });
        var title = AkbTheme.CreateSectionTitle("AKB");
        title.Margin = new Thickness(0);
        titleRow.Children.Add(title);
        header.Children.Add(titleRow);

        _summaryLine = AkbTheme.CreateBody("Checking status...", muted: true, size: 12);
        _summaryLine.Margin = new Thickness(0, 0, 0, 8);

        _metricsRow = new WrapPanel { Margin = new Thickness(0, 0, 0, 8) };

        var actions = new WrapPanel();
        actions.Children.Add(AkbTheme.CreateButton("Open AKB", (_, _) => _requestOpen(), primary: true, iconPath: AkbIcons.Book));
        actions.Children.Add(AkbTheme.CreateButton("Refresh", (_, _) => _ = RefreshAsync(), iconPath: AkbIcons.Refresh));

        var stack = new StackPanel();
        stack.Children.Add(header);
        stack.Children.Add(_summaryLine);
        stack.Children.Add(_metricsRow);
        stack.Children.Add(actions);

        Content = AkbTheme.CreateCard(stack, new Thickness(16, 14, 16, 14));

        _timer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(15) };
        _timer.Tick += (_, _) => _ = RefreshAsync();

        IsVisibleChanged += OnVisibleChanged;
        Loaded += (_, _) =>
        {
            if (IsVisible && !_disposed)
            {
                _timer.Start();
                _ = RefreshAsync();
            }
        };
    }

    private void OnVisibleChanged(object sender, DependencyPropertyChangedEventArgs e)
    {
        if (_disposed) return;
        if (IsVisible)
        {
            _timer.Start();
            _ = RefreshAsync();
        }
        else
        {
            _timer.Stop();
        }
    }

    private async Task RefreshAsync()
    {
        if (_disposed || _refreshInFlight || !IsVisible) return;
        _refreshInFlight = true;
        try
        {
            var result = await _client.GetTrayStatusAsync(_lifetimeCts.Token).ConfigureAwait(false);
            if (_disposed) return;

            if (!result.Succeeded)
            {
                await Dispatcher.InvokeAsync(() =>
                {
                    if (_disposed) return;
                    _stateBadgeHost.Child = AkbTheme.CreateBadge("Setup needed", BadgeTone.Danger);
                    _summaryLine.Text = "Open Settings to set the AKB path.";
                    _metricsRow.Children.Clear();
                });
                return;
            }

            var snap = AkbJsonParsers.ParseTrayStatus(result.Stdout);
            await Dispatcher.InvokeAsync(() =>
            {
                if (_disposed) return;
                var (badgeText, tone) = snap.MonitorRunning
                    ? (snap.MonitorPaused ? ("Paused", BadgeTone.Neutral) : ("Running", BadgeTone.Accent))
                    : ("Stopped", BadgeTone.Neutral);
                _stateBadgeHost.Child = AkbTheme.CreateBadge(badgeText, tone);

                _summaryLine.Text = snap.QueueReconciliationRequired > 0
                    ? $"{snap.QueueReconciliationRequired} item(s) need your review."
                    : (snap.QueueEligibleNow > 0
                        ? $"{snap.QueueEligibleNow} item(s) waiting in queue."
                        : "No items waiting.");

                _metricsRow.Children.Clear();
                _metricsRow.Children.Add(AkbTheme.CreateBadge(
                    snap.QueueActive > 0 ? $"Active: {snap.QueueActive}" : $"Queue: {snap.QueueTotal}",
                    snap.QueueActive > 0 ? BadgeTone.Accent : BadgeTone.Neutral,
                    showDot: false));

                if (snap.TelegramEnabled)
                {
                    _metricsRow.Children.Add(AkbTheme.CreateBadge($"Telegram: {snap.TelegramLabel}", BadgeTone.Accent, showDot: false));
                }

                _metricsRow.Children.Add(AkbTheme.CreateBadge(
                    snap.UnattendedExternalEnabled
                        ? (snap.UnattendedDailyLimitReached
                            ? $"Cloud AI: 0/{snap.UnattendedDailyLimit} left"
                            : $"Cloud AI: {snap.UnattendedRemainingToday}/{snap.UnattendedDailyLimit} left")
                        : "Local AI only",
                    snap.UnattendedDailyLimitReached ? BadgeTone.Danger : BadgeTone.Neutral,
                    showDot: false));
            });
        }
        catch (OperationCanceledException)
        {
            // Clean shutdown.
        }
        catch
        {
            if (!_disposed)
            {
                await Dispatcher.InvokeAsync(() =>
                {
                    if (_disposed) return;
                    _stateBadgeHost.Child = AkbTheme.CreateBadge("Offline", BadgeTone.Danger);
                    _summaryLine.Text = "Could not reach AKB. Open AKB to check Settings.";
                });
            }
        }
        finally
        {
            _refreshInFlight = false;
        }
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _timer.Stop();
        IsVisibleChanged -= OnVisibleChanged;
        _lifetimeCts.Cancel();
        _lifetimeCts.Dispose();
    }
}
