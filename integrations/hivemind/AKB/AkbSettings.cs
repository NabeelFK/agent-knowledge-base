using System.IO;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace HiveMind.AKB;

/// <summary>
/// Small, app-owned bridge settings persisted strictly under %APPDATA%\HiveMind\a-k-b.json.
/// Never stores credentials, API keys, or AKB workspace data.
/// </summary>
public sealed class AkbBridgeSettings
{
    public const int CurrentSchemaVersion = 1;

    [JsonPropertyName("schemaVersion")]
    public int SchemaVersion { get; set; } = CurrentSchemaVersion;

    [JsonPropertyName("akbExecutable")]
    public string AkbExecutable { get; set; } = string.Empty;

    [JsonPropertyName("configPath")]
    public string ConfigPath { get; set; } = string.Empty;

    [JsonPropertyName("captureDirectory")]
    public string CaptureDirectory { get; set; } = string.Empty;

    [JsonPropertyName("defaultSearchMode")]
    public string DefaultSearchMode { get; set; } = "keyword";

    [JsonPropertyName("pollSeconds")]
    public int PollSeconds { get; set; } = 5;

    [JsonIgnore]
    public static string DefaultPath => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
        "HiveMind",
        "a-k-b.json");

    public static AkbBridgeSettings Load(string? path = null)
    {
        var target = path ?? DefaultPath;
        try
        {
            if (!File.Exists(target))
            {
                return new AkbBridgeSettings();
            }

            var raw = File.ReadAllText(target, Encoding.UTF8);
            var parsed = JsonSerializer.Deserialize<AkbBridgeSettings>(raw);
            return Normalize(parsed ?? new AkbBridgeSettings());
        }
        catch
        {
            return new AkbBridgeSettings();
        }
    }

    public void Save(string? path = null)
    {
        Normalize(this);
        var target = path ?? DefaultPath;
        var directory = Path.GetDirectoryName(target);
        if (!string.IsNullOrWhiteSpace(directory))
        {
            Directory.CreateDirectory(directory);
        }

        var json = JsonSerializer.Serialize(
            this,
            new JsonSerializerOptions { WriteIndented = true });

        var temp = target + ".tmp";
        var utf8NoBom = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
        File.WriteAllText(temp, json, utf8NoBom);
        File.Move(temp, target, overwrite: true);
    }

    public static AkbBridgeSettings Normalize(AkbBridgeSettings settings)
    {
        settings.SchemaVersion = CurrentSchemaVersion;
        settings.AkbExecutable = (settings.AkbExecutable ?? string.Empty).Trim();
        settings.ConfigPath = (settings.ConfigPath ?? string.Empty).Trim();
        settings.CaptureDirectory = (settings.CaptureDirectory ?? string.Empty).Trim();
        settings.DefaultSearchMode = settings.DefaultSearchMode is "keyword" or "semantic" or "hybrid"
            ? settings.DefaultSearchMode
            : "keyword";
        settings.PollSeconds = Math.Clamp(settings.PollSeconds, 3, 60);
        return settings;
    }

    /// <summary>
    /// Resolve the configured AKB executable, or probe standard PATH entries without launching a shell.
    /// </summary>
    public string ResolveExecutable()
    {
        if (!string.IsNullOrWhiteSpace(AkbExecutable))
        {
            return AkbExecutable;
        }

        var pathEnv = Environment.GetEnvironmentVariable("PATH") ?? string.Empty;
        foreach (var segment in pathEnv.Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries))
        {
            var trimmed = segment.Trim().Trim('"');
            if (string.IsNullOrEmpty(trimmed))
            {
                continue;
            }

            foreach (var candidateName in new[] { "akb.exe", "akb" })
            {
                var full = Path.Combine(trimmed, candidateName);
                if (File.Exists(full))
                {
                    return full;
                }
            }
        }

        return "akb";
    }
}
