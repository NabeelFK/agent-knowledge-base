using System.Diagnostics;
using System.IO;
using System.Text;

namespace HiveMind.AKB;

/// <summary>
/// Safe, argument-array-only bridge to the standalone AKB CLI.
/// Never invokes a shell, never accesses SQLite directly, and bounds runtime and output size.
/// </summary>
public sealed class AkbCliClient
{
    public const int MaxOutputBytes = 4 * 1024 * 1024;
    private readonly Func<AkbBridgeSettings> _settingsProvider;

    public AkbCliClient(Func<AkbBridgeSettings> settingsProvider)
    {
        _settingsProvider = settingsProvider;
    }

    public static IReadOnlyList<string> BuildArguments(AkbBridgeSettings settings, IEnumerable<string> subcommandArgs)
    {
        var args = new List<string>();
        if (!string.IsNullOrWhiteSpace(settings.ConfigPath))
        {
            args.Add("--config");
            args.Add(settings.ConfigPath.Trim());
        }

        foreach (var item in subcommandArgs)
        {
            args.Add(item);
        }

        return args;
    }

    public async Task<AkbCliResult> RunAsync(
        IEnumerable<string> subcommandArgs,
        TimeSpan? timeout = null,
        CancellationToken cancellationToken = default)
    {
        var settings = _settingsProvider();
        var executable = settings.ResolveExecutable();
        var fullArgs = BuildArguments(settings, subcommandArgs);
        var effectiveTimeout = timeout ?? TimeSpan.FromSeconds(25);

        var startInfo = new ProcessStartInfo
        {
            FileName = executable,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8,
        };
        startInfo.Environment["PYTHONUTF8"] = "1";
        startInfo.Environment["PYTHONIOENCODING"] = "utf-8";

        foreach (var arg in fullArgs)
        {
            startInfo.ArgumentList.Add(arg);
        }

        Process? process = null;
        try
        {
            process = Process.Start(startInfo);
            if (process is null)
            {
                return new AkbCliResult(
                    -1,
                    string.Empty,
                    string.Empty,
                    TimedOut: false,
                    ErrorMessage: $"Could not start AKB executable '{executable}'.");
            }

            using var linkedCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            linkedCts.CancelAfter(effectiveTimeout);

            var stdoutTask = ReadBoundedAsync(process.StandardOutput, MaxOutputBytes, linkedCts.Token);
            var stderrTask = ReadBoundedAsync(process.StandardError, 256 * 1024, linkedCts.Token);

            await process.WaitForExitAsync(linkedCts.Token).ConfigureAwait(false);
            var stdout = await stdoutTask.ConfigureAwait(false);
            var stderr = await stderrTask.ConfigureAwait(false);

            var errMsg = process.ExitCode == 0 ? null : AkbJsonParsers.ExtractCliError(stdout, stderr);
            return new AkbCliResult(process.ExitCode, stdout, stderr, TimedOut: false, ErrorMessage: errMsg);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            TryKill(process);
            return new AkbCliResult(
                -1,
                string.Empty,
                string.Empty,
                TimedOut: true,
                ErrorMessage: $"AKB command timed out after {(int)effectiveTimeout.TotalSeconds}s.");
        }
        catch (OperationCanceledException)
        {
            TryKill(process);
            throw;
        }
        catch (Exception ex)
        {
            TryKill(process);
            return new AkbCliResult(
                -1,
                string.Empty,
                string.Empty,
                TimedOut: false,
                ErrorMessage: $"Unable to run AKB ('{executable}'): {ex.Message}");
        }
        finally
        {
            process?.Dispose();
        }
    }

    public Task<AkbCliResult> GetTrayStatusAsync(CancellationToken ct = default)
        => RunAsync(["tray", "status", "--json"], TimeSpan.FromSeconds(10), ct);

    public Task<AkbCliResult> GetServiceStatusAsync(CancellationToken ct = default)
        => RunAsync(["service", "status", "--json"], TimeSpan.FromSeconds(10), ct);

    public Task<AkbCliResult> SetServiceActionAsync(string action, CancellationToken ct = default)
        => RunAsync(["service", action, "--json"], TimeSpan.FromSeconds(20), ct);

    public Task<AkbCliResult> GetStatsAsync(CancellationToken ct = default)
        => RunAsync(["stats", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> SearchAsync(
        string? query,
        string mode,
        string? collection,
        int limit,
        int offset = 0,
        CancellationToken ct = default)
    {
        var args = new List<string> { "search" };
        var trimmedQuery = (query ?? string.Empty).Trim();
        if (!string.IsNullOrEmpty(trimmedQuery))
        {
            args.Add(trimmedQuery);
            if (mode is "keyword" or "semantic" or "hybrid")
            {
                args.Add("--mode");
                args.Add(mode);
            }
        }
        args.Add("--kind");
        args.Add("knowledge");
        args.Add("--limit");
        args.Add(Math.Clamp(limit, 1, 100).ToString());
        if (offset > 0)
        {
            args.Add("--offset");
            args.Add(offset.ToString());
        }
        if (!string.IsNullOrWhiteSpace(collection))
        {
            args.Add("--collection");
            args.Add(collection.Trim());
        }
        args.Add("--json");
        return RunAsync(args, TimeSpan.FromSeconds(30), ct);
    }

    public Task<AkbCliResult> GetKnowledgeAsync(string sourceId, CancellationToken ct = default)
        => RunAsync(["get", sourceId, "--content", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> GetEvidenceAsync(string sourceId, CancellationToken ct = default)
        => RunAsync(["evidence", sourceId, "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> ListVisualsAsync(string sourceId, CancellationToken ct = default)
        => RunAsync(["visuals", "list", sourceId, "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> ListCollectionsAsync(CancellationToken ct = default)
        => RunAsync(["collections", "list", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> ListResourcesAsync(CancellationToken ct = default)
        => RunAsync(["resources", "list", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> ListJobsAsync(CancellationToken ct = default)
        => RunAsync(["queue", "list", "--limit", "50", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> SubmitInboxUrlAsync(string url, string? title, string? note, string? collection, CancellationToken ct = default)
    {
        var args = new List<string> { "inbox", "add", url.Trim(), "--origin", "hivemind" };
        AppendOptionalMetadata(args, title, note, collection);
        args.Add("--json");
        return RunAsync(args, TimeSpan.FromSeconds(20), ct);
    }

    public Task<AkbCliResult> SubmitInboxTextAsync(string text, string? title, string? note, string? collection, CancellationToken ct = default)
    {
        var args = new List<string> { "inbox", "add", "--text", text, "--origin", "hivemind" };
        AppendOptionalMetadata(args, title, note, collection);
        args.Add("--json");
        return RunAsync(args, TimeSpan.FromSeconds(20), ct);
    }

    public Task<AkbCliResult> SubmitInboxFileAsync(string filePath, string? title, string? note, string? collection, CancellationToken ct = default)
    {
        var args = new List<string> { "inbox", "add", "--file", filePath.Trim(), "--origin", "hivemind" };
        AppendOptionalMetadata(args, title, note, collection);
        args.Add("--json");
        return RunAsync(args, TimeSpan.FromSeconds(20), ct);
    }

    public Task<AkbCliResult> ControlJobAsync(string action, string jobId, CancellationToken ct = default)
        => RunAsync(["queue", action, jobId, "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> RunOneLocalJobAsync(string? jobId, CancellationToken ct = default)
    {
        var args = new List<string> { "queue", "run", "--limit", "1", "--no-download" };
        if (!string.IsNullOrWhiteSpace(jobId))
        {
            args.Add("--job");
            args.Add(jobId.Trim());
        }
        args.Add("--json");
        return RunAsync(args, TimeSpan.FromMinutes(3), ct);
    }

    public Task<AkbCliResult> GetProvidersStatusAsync(CancellationToken ct = default)
        => RunAsync(["providers", "status", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> GetProvidersRuntimeAsync(CancellationToken ct = default)
        => RunAsync(["providers", "runtime", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> GetPermissionsShowAsync(CancellationToken ct = default)
        => RunAsync(["permissions", "show", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> GetAgentStatusAsync(string client, CancellationToken ct = default)
        => RunAsync(["agents", "status", client, "--scope", "user", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> DetectAgentsAsync(CancellationToken ct = default)
        => RunAsync(["agents", "detect", "--json"], TimeSpan.FromSeconds(15), ct);

    public Task<AkbCliResult> GetCaptureStatusAsync(CancellationToken ct = default)
        => RunAsync(["capture", "status", "--json"], TimeSpan.FromSeconds(10), ct);

    public Task<AkbCliResult> ValidateConfigAsync(CancellationToken ct = default)
        => RunAsync(["config", "validate", "--json"], TimeSpan.FromSeconds(10), ct);

    private static void AppendOptionalMetadata(List<string> args, string? title, string? note, string? collection)
    {
        if (!string.IsNullOrWhiteSpace(title))
        {
            args.Add("--title");
            args.Add(title.Trim());
        }
        if (!string.IsNullOrWhiteSpace(note))
        {
            args.Add("--note");
            args.Add(note.Trim());
        }
        if (!string.IsNullOrWhiteSpace(collection))
        {
            args.Add("--collection");
            args.Add(collection.Trim());
        }
    }

    private static async Task<string> ReadBoundedAsync(StreamReader reader, int maxBytes, CancellationToken ct)
    {
        var sb = new StringBuilder();
        var buffer = new char[4096];
        var remaining = maxBytes;
        while (remaining > 0)
        {
            var read = await reader.ReadAsync(buffer.AsMemory(0, Math.Min(buffer.Length, remaining)), ct).ConfigureAwait(false);
            if (read == 0)
            {
                break;
            }
            sb.Append(buffer, 0, read);
            remaining -= read;
        }
        return sb.ToString();
    }

    private static void TryKill(Process? process)
    {
        if (process is null)
        {
            return;
        }
        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
            }
        }
        catch
        {
            // Ignore races with process exit.
        }
    }
}
