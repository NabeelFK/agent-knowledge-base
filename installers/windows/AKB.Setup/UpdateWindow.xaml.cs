using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;

namespace AkbSetup;

/// <summary>Shows a release and lets the owner decide. AKB's own command line does the work.</summary>
public partial class UpdateWindow : Window
{
    private const string Releases = "https://github.com/NabeelFK/agent-knowledge-base/releases";
    private readonly string python, config;
    private string page = Releases, version = "", installed = "";
    private bool busy;

    internal UpdateWindow(string python, string config)
    {
        InitializeComponent();
        this.python = python;
        this.config = config;
        Loaded += async (_, _) => await Run("Checking for updates…", async () => Show(await Call("check")));
        Closing += (_, args) => args.Cancel = busy;
    }

    private Task<JsonElement> Call(string action, params string[] options) =>
        CallAsync(python, config, action, options);

    internal static async Task<JsonElement> CallAsync(string python, string config, string action, params string[] options)
    {
        var start = new ProcessStartInfo(python) {
            WorkingDirectory = Path.GetDirectoryName(python)!, UseShellExecute = false,
            CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true,
            StandardOutputEncoding = Encoding.UTF8
        };
        foreach (var arg in new[] { "-X", "utf8", "-m", "akb", "--config", config, "update", action, "--json" }.Concat(options))
            start.ArgumentList.Add(arg);
        using var child = Process.Start(start) ?? throw new IOException();
        child.StandardInput.Close();
        var json = await child.StandardOutput.ReadToEndAsync();
        await child.WaitForExitAsync();
        return JsonSerializer.Deserialize<JsonElement>(json);
    }

    private static string Text(JsonElement data, string name) =>
        data.TryGetProperty(name, out var value) && value.ValueKind == JsonValueKind.String ? value.GetString()! : "";

    private static string? Problem(JsonElement data) =>
        data.TryGetProperty("error", out var error) && error.ValueKind == JsonValueKind.Object
            ? Text(error, "message") : null;

    private void Show(JsonElement data)
    {
        if (Problem(data) is { } problem) { Say(problem, error: true); return; }
        installed = Text(data, "installed");
        version = Text(data, "latest");
        var available = data.GetProperty("update_available").GetBoolean();
        var failed = Text(data, "error").Length != 0;
        var windows = Text(data, "install_kind") == "windows-installer";
        Heading.Text = available ? $"AKB {version} is available" : failed ? "Updates" : "AKB is up to date";
        Versions.Text = $"Installed: {installed}. Latest stable release: {(version.Length == 0 ? "not known" : version)}.";
        var link = Text(data, "release_url");
        page = link.StartsWith(Releases, StringComparison.Ordinal) ? link : Releases;
        Notes.Text = Text(data, "notes");
        Notes.Visibility = Notes.Text.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
        Download.Visibility = available && windows ? Visibility.Visible : Visibility.Collapsed;
        Install.Visibility = Visibility.Collapsed;
        if (failed) Say("AKB could not check GitHub just now. Try again later.", error: true);
        else Say(available && !windows ? Text(data, "instructions") : "");
    }

    private async void CheckClicked(object sender, RoutedEventArgs e) =>
        await Run("Checking for updates…", async () => Show(await Call("check")));

    private async void DownloadClicked(object sender, RoutedEventArgs e) =>
        await Run("Downloading and verifying the installer…", async () =>
        {
            var data = await Call("download");
            if (Problem(data) is { } problem) { Say(problem, error: true); return; }
            version = Text(data, "version");
            Install.Visibility = Visibility.Visible;
            Say($"The download matches its published checksum.\nSHA-256 {Text(data, "sha256")}\n\n{Text(data, "signature")}");
        });

    private async void InstallClicked(object sender, RoutedEventArgs e)
    {
        if (MessageBox.Show(this, $"Install AKB {version} over {installed}?\n\n" +
            "AKB closes its monitor and tray, saves a database backup and opens the installer. A running job is never interrupted. " +
            "Your knowledge, settings and credentials stay in place.\n\n" +
            "The checksum was verified. The installer has no code signature, so Windows may warn you about an unknown publisher.",
            "Install update", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) != MessageBoxResult.Yes)
            return;
        var started = false;
        await Run("Closing AKB…", async () =>
        {
            var data = await Call("install", "--yes");
            if (Problem(data) is { } problem) { Say(problem, error: true); return; }
            started = data.TryGetProperty("started", out var value) && value.GetBoolean();
        });
        // Setup runs from the folder that the installer replaces.
        if (started) Application.Current.Shutdown();
    }

    private void PageClicked(object sender, RoutedEventArgs e)
    {
        try { Process.Start(new ProcessStartInfo(page) { UseShellExecute = true })?.Dispose(); }
        catch (System.ComponentModel.Win32Exception) { Say($"Open {page} in your browser.", error: true); }
    }

    private async Task Run(string message, Func<Task> work)
    {
        if (busy) return;
        busy = true;
        Actions.IsEnabled = false;
        Busy.Visibility = Visibility.Visible;
        Say(message);
        try { await work(); }
        catch (Exception ex) when (ex is IOException or JsonException or InvalidOperationException
            or KeyNotFoundException or System.ComponentModel.Win32Exception)
        {
            Say("AKB could not finish the request. Nothing was installed.", error: true);
        }
        finally
        {
            busy = false;
            Busy.Visibility = Visibility.Collapsed;
            Actions.IsEnabled = true;
        }
    }

    private void Say(string message, bool error = false)
    {
        Feedback.Text = message;
        Feedback.SetResourceReference(TextBlock.ForegroundProperty, error ? "ErrorInk" : "Ink");
    }
}
