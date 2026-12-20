using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;

namespace AkbSetup;

internal sealed class SetupClient : IDisposable
{
    private readonly Process process;

    internal SetupClient(string python, string config)
    {
        var start = new ProcessStartInfo(python)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            StandardInputEncoding = new UTF8Encoding(false),
            StandardOutputEncoding = Encoding.UTF8,
            WorkingDirectory = Path.GetDirectoryName(python)!
        };
        foreach (var arg in new[] { "-X", "utf8", "-m", "akb.onboarding", config })
            start.ArgumentList.Add(arg);
        process = Process.Start(start) ?? throw new IOException("AKB could not start.");
    }

    internal async Task<JsonElement> CallAsync(string action, params (string Name, object? Value)[] fields)
    {
        var request = new Dictionary<string, object?> { ["version"] = 1, ["action"] = action };
        foreach (var (name, value) in fields) request[name] = value;
        await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(request));
        await process.StandardInput.FlushAsync();
        var output = await process.StandardOutput.ReadLineAsync().WaitAsync(TimeSpan.FromMinutes(2));
        if (output is null) throw new IOException("AKB did not respond. Reopen AKB Setup and try again.");
        using var document = JsonDocument.Parse(output);
        var response = document.RootElement;
        if (!response.GetProperty("ok").GetBoolean())
            throw new SetupRequestException(action,
                response.TryGetProperty("code", out var code) ? code.GetString() ?? "" : "");
        return response.GetProperty("data").Clone();
    }

    public void Dispose()
    {
        try
        {
            process.StandardInput.Close();
            if (!process.WaitForExit(500)) process.Kill(entireProcessTree: true);
        }
        catch (InvalidOperationException) { }
        finally { process.Dispose(); }
    }
}

internal sealed class SetupRequestException(string action, string code) : Exception
{
    internal string Action { get; } = action;
    internal string Code { get; } = code;
}
