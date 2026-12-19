using System.IO;
using System.Windows;

namespace HiveMind.AKB;

/// <summary>
/// HiveMind Reflection ABI v1 entry point for Agent Knowledge Base.
/// No reference to any HiveMind assembly is required (see APP_SPEC.md).
/// </summary>
public static class ModuleEntry
{
    private static readonly object Sync = new();
    private static AkbBridgeSettings _settings = AkbBridgeSettings.Load();
    private static readonly AkbCliClient Client = new(() =>
    {
        lock (Sync)
        {
            return _settings;
        }
    });

    private static CancellationTokenSource _shutdownCts = new();
    private static volatile bool _lastKnownRunning;
    private static volatile bool _isChanging;

    public static event Action? DashboardOpenRequested;
    public static event Action? DashboardRunStateChanged;

    private static string StatePath => AkbBridgeSettings.DefaultPath;

    /// <summary>Called once on the UI thread per open panel lifetime. Returns promptly.</summary>
    public static UIElement CreatePanel()
    {
        return new AkbPanel(
            Client,
            GetSettings,
            SaveSettings,
            UpdateObservedRunningState);
    }

    /// <summary>Compact Home dashboard widget cached independently from the full panel.</summary>
    public static UIElement CreateDashboardWidget()
    {
        return new AkbDashboardWidget(Client, () => DashboardOpenRequested?.Invoke());
    }

    /// <summary>Brings the app's connection settings view into focus.</summary>
    public static void ShowSettings(UIElement panel)
    {
        if (panel is AkbPanel akbPanel)
        {
            akbPanel.ShowSettings();
        }
    }

    /// <summary>Reports the global AKB background monitor running state (ABI v1 JSON).</summary>
    public static string GetDashboardRunState()
    {
        // Fast synchronous check returns cached state; live refresh happens via toggle or panel poll.
        return AkbJsonParsers.FormatDashboardRunStateJson(
            isRunning: _lastKnownRunning,
            isChanging: _isChanging,
            canToggle: true);
    }

    /// <summary>Starts or stops the AKB background monitor service via AKB's owner CLI.</summary>
    public static async Task<string> SetDashboardRunning(bool running)
    {
        _isChanging = true;
        RaiseRunStateChanged();
        try
        {
            var action = running ? "start" : "stop";
            var res = await Client.SetServiceActionAsync(action, _shutdownCts.Token).ConfigureAwait(false);
            if (res.Succeeded)
            {
                _lastKnownRunning = running;
                return AkbJsonParsers.FormatDashboardActionResultJson(
                    success: true,
                    message: running ? "AKB monitor started." : "AKB monitor stopped.");
            }

            return AkbJsonParsers.FormatDashboardActionResultJson(
                success: false,
                message: res.ErrorMessage ?? $"AKB monitor {action} failed.");
        }
        catch (OperationCanceledException)
        {
            return AkbJsonParsers.FormatDashboardActionResultJson(false, "Canceled during shutdown.");
        }
        catch (Exception ex)
        {
            return AkbJsonParsers.FormatDashboardActionResultJson(false, ex.Message);
        }
        finally
        {
            _isChanging = false;
            RaiseRunStateChanged();
        }
    }

    public static void Shutdown()
    {
        CancelInFlight();
    }

    /// <summary>
    /// Releases host-thread resources before returning a completed/bounded task (never touches WPF after await).
    /// </summary>
    public static Task ShutdownAsync()
    {
        CancelInFlight();
        return Task.CompletedTask;
    }

    /// <summary>
    /// Declares ONLY this HiveMind app's small bridge settings file.
    /// Never declares AKB's independent workspace, SQLite database, config.toml, or Obsidian vault.
    /// </summary>
    public static string[] GetDataPaths() => [StatePath];

    public static void Uninstall(bool removeData) => Uninstall(removeData, productRemoval: false);

    public static void Uninstall(bool removeData, bool productRemoval)
    {
        _ = productRemoval;
        CancelInFlight();
        if (!removeData)
        {
            return;
        }

        try
        {
            if (File.Exists(StatePath))
            {
                File.Delete(StatePath);
            }
        }
        catch
        {
            // A locked settings file must never break HiveMind uninstallation.
        }
    }

    private static AkbBridgeSettings GetSettings()
    {
        lock (Sync)
        {
            return _settings;
        }
    }

    private static void SaveSettings(AkbBridgeSettings updated)
    {
        updated.Save(StatePath);
        lock (Sync)
        {
            _settings = updated;
        }
    }

    private static void UpdateObservedRunningState(bool running)
    {
        if (_lastKnownRunning == running)
        {
            return;
        }

        _lastKnownRunning = running;
        RaiseRunStateChanged();
    }

    private static void RaiseRunStateChanged()
    {
        try
        {
            DashboardRunStateChanged?.Invoke();
        }
        catch
        {
            // Isolate host event listeners.
        }
    }

    private static void CancelInFlight()
    {
        lock (Sync)
        {
            try
            {
                _shutdownCts.Cancel();
            }
            catch
            {
                // Ignore double-cancel during idempotent shutdown.
            }
            _shutdownCts.Dispose();
            _shutdownCts = new CancellationTokenSource();
        }
    }
}
