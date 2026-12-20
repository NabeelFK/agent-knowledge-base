using System.Diagnostics;
using System.IO;
using System.Windows;
using System.Windows.Controls;

namespace AkbSetup;

public partial class SetupWindow
{
    private static readonly (string Name, string Key, string Command, string Package, string Purpose, string Guide)[] VideoTools =
    [
        ("FFmpeg", "ffmpeg", "ffmpeg", "Gyan.FFmpeg", "Extracts audio and video frames.", "https://ffmpeg.org/download.html"),
        ("FFprobe", "ffprobe", "ffprobe", "Gyan.FFmpeg", "Reads video and audio information.", "https://ffmpeg.org/download.html"),
        ("yt-dlp", "yt_dlp", "yt-dlp", "yt-dlp.yt-dlp", "Downloads supported public videos when allowed.", "https://github.com/yt-dlp/yt-dlp/wiki/Installation")
    ];

    private static string WinGetLinks => Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Microsoft", "WinGet", "Links");

    private void MediaPage()
    {
        AddHelper(Page, "Install tools for the media features you use. You can save settings and finish media setup later.");
        var environment = discovery.GetProperty("environment");
        var tools = environment.GetProperty("tools");
        var resolved = environment.GetProperty("resolved_tools");
        var video = Card(Page, "Video tools");
        var winget = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "Microsoft", "WindowsApps", "winget.exe");
        var canInstall = File.Exists(winget);
        var missing = VideoTools.Where(item => resolved.GetProperty(item.Name).ValueKind == System.Text.Json.JsonValueKind.Null &&
            Current($"tools.{item.Key}") == item.Command).Select(item => item.Package).Distinct().ToArray();
        if (missing.Length != 0)
        {
            var install = ActionButton(video, "Install missing tools", () => _ = Execute(() => InstallVideoTools(winget, missing)));
            install.IsEnabled = canInstall;
            if (missing.Contains("Gyan.FFmpeg"))
                AddHelper(video, "One FFmpeg package installs both FFmpeg and FFprobe.");
            if (!canInstall)
                AddHelper(video, "Install from the publisher links below, or enable Windows App Installer to install here.");
        }
        foreach (var item in VideoTools)
        {
            var detected = tools.GetProperty(item.Key).GetProperty("available").GetBoolean();
            var path = resolved.GetProperty(item.Name);
            var state = detected ? "Detected" : path.ValueKind == System.Text.Json.JsonValueKind.Null ? "Missing" : "Could not run";
            var row = new DockPanel { Margin = new(0, 10, 0, 0), LastChildFill = true,
                MaxWidth = 612, HorizontalAlignment = HorizontalAlignment.Left };
            row.SetBinding(WidthProperty, new System.Windows.Data.Binding(nameof(ActualWidth)) { Source = video });
            var tag = Wrapped(state, 13);
            tag.SetResourceReference(TextBlock.ForegroundProperty, detected ? "Muted" : "ErrorInk");
            tag.VerticalAlignment = VerticalAlignment.Top;
            DockPanel.SetDock(tag, Dock.Right);
            row.Children.Add(tag);
            var description = new StackPanel();
            row.Children.Add(description);
            var title = Wrapped(item.Name);
            title.FontWeight = FontWeights.SemiBold;
            description.Children.Add(title);
            AddHelper(description, item.Purpose);
            if (!detected)
                AddHelper(description, item.Name switch
                {
                    "FFmpeg" => "Audio and frame extraction need FFmpeg.",
                    "FFprobe" => "Media inspection needs FFprobe.",
                    _ => "Downloads from supported sources need yt-dlp."
                });
            video.Children.Add(row);
            if (!detected)
            {
                var setup = new WrapPanel();
                video.Children.Add(setup);
                if (canInstall && missing.Contains(item.Package) &&
                    (item.Name != "FFprobe" || tools.GetProperty("ffmpeg").GetProperty("available").GetBoolean()))
                    ActionButton(setup, item.Package == "Gyan.FFmpeg" ? "Install FFmpeg and FFprobe" : "Install yt-dlp",
                        () => _ = Execute(() => InstallVideoTools(winget, [item.Package])));
                if (!canInstall || !missing.Contains(item.Package))
                    WebLink(setup, $"{item.Name} manual setup", item.Guide);
            }
            Details(video, $"{item.Name} location and setup", area =>
            {
                if (path.GetString() is string executable)
                    ReadableValue(area, executable, $"{item.Name} detected path");
                AddField(Field($"tools.{item.Key}"), area);
                var choices = new WrapPanel();
                area.Children.Add(choices);
                if (item.Name == "FFprobe" && !detected && resolved.GetProperty("FFmpeg").GetString() is string ffmpeg)
                {
                    var companion = Path.Combine(Path.GetDirectoryName(ffmpeg)!, "ffprobe.exe");
                    if (File.Exists(companion))
                        ActionButton(choices, "Use FFprobe beside FFmpeg", () => _ = Execute(async () =>
                        {
                            foreach (var read in readFields) read();
                            Remember("tools.ffprobe", companion);
                            await LoadDiscovery(force: true);
                            Render();
                        }));
                }
                WebLink(choices, $"{item.Name} downloads", item.Guide);
            });
        }

        var voice = Card(Page, "Speech transcription");
        var whisper = environment.GetProperty("whisper");
        var verified = whisper.GetProperty("verified").GetBoolean();
        var whisperFilter = tools.GetProperty("ffmpeg_whisper").GetProperty("available").GetBoolean();
        var modelPath = Text(whisper, "path");
        AddHelper(voice, "Whisper converts speech into text. Transcription needs a usable model and FFmpeg with Whisper support.");
        AddHelper(voice, verified ? "Whisper model verified." :
            File.Exists(modelPath) ? "Whisper model found. Its file could not be verified." : "Whisper model missing.");
        if (!whisperFilter)
            AddHelper(voice, "Setup required. FFmpeg with Whisper support was not detected.");
        var download = description.GetProperty("whisper_download");
        var size = download.GetProperty("size_mib").GetInt32();
        if (!verified)
            ActionButton(voice, $"Download English model ({size} MiB)", () => _ = Execute(() => DownloadWhisper(size)));
        Details(voice, "Use a model you already have", area =>
        {
            if (File.Exists(modelPath)) PathValue(area, modelPath, "Whisper model");
            AddField(Field("whisper.model"), area);
        });
        Details(voice, "Transcription options", area =>
        {
            AddField(Field("whisper.sha256"), area);
            AddField(Field("whisper.gpu"), area);
            AddHelper(area, "GPU transcription requires a compatible FFmpeg build and graphics device. CPU works without GPU support.");
            WebLink(area, "Whisper setup guide", "https://github.com/NabeelFK/agent-knowledge-base/blob/main/docs/installation.md#whisper-speech-model");
        });

        var ocr = Card(Page, "On-screen text recognition");
        AddHelper(ocr, "PaddleOCR reads text appearing in video frames. Install PaddleOCR and its models manually or reuse an existing environment. GPU use also needs compatible CUDA and drivers.");
        var worker = environment.GetProperty("ocr");
        AddHelper(ocr, worker.GetProperty("paddle_available").GetBoolean()
            ? "PaddleOCR packages detected in the selected Python environment. Text recognition has not been tested."
            : "PaddleOCR was not detected in the current Python environment. You can choose a separate one.");
        AddField(Field("ocr.enabled"), ocr);
        if (Value("ocr.enabled").ValueKind == System.Text.Json.JsonValueKind.True)
        {
            AddField(Field("ocr.device"), ocr);
            if (Current("ocr.device").StartsWith("gpu:"))
                AddHelper(ocr, discovery.GetProperty("hardware").GetProperty("nvidia_gpus").GetArrayLength() == 0
                    ? "No NVIDIA GPU detected. Select CPU if this computer has no compatible GPU."
                    : "NVIDIA GPU detected. CUDA compatibility still needs to be checked in your OCR environment.");
            AddHelper(ocr, worker.GetProperty("models_available").GetBoolean()
                ? "Both model folders found. The models have not been tested."
                : "Setup required. Select both model folders to read on-screen text.");
            Details(ocr, "Use an existing OCR environment", area =>
            {
                ReadableValue(area, Text(worker, "interpreter"), "Python environment checked");
                AddField(Field("ocr.python"), area);
                AddField(Field("ocr.detection_dir"), area);
                AddField(Field("ocr.recognition_dir"), area);
            });
        }
        WebLink(ocr, "PaddleOCR installation and model guide", "https://www.paddleocr.ai/latest/en/quick_start.html");
        ActionButton(Page, "Check tools and models", () => _ = Execute(CheckAgain));
    }

    private async Task InstallVideoTools(string winget, string[] packages)
    {
        var names = packages.Select(package =>
            package == "Gyan.FFmpeg" ? "FFmpeg and FFprobe" : "yt-dlp");
        if (MessageBox.Show(this,
            $"Install {string.Join(", ", names)} for your Windows account using Windows Package Manager? " +
            "Setup skips upgrades and leaves other packages alone.",
            "Install video tools", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) != MessageBoxResult.Yes) return;
        foreach (var read in readFields) read();
        var failed = new List<string>();
        foreach (var package in packages)
        {
            Status.Text = package == "Gyan.FFmpeg" ? "Installing FFmpeg and FFprobe…" : "Installing yt-dlp…";
            if (await RunChild(winget,
                ["install", "--id", package, "--exact", "--source", "winget", "--scope", "user",
                    "--no-upgrade", "--skip-dependencies", "--disable-interactivity"]) != 0)
                failed.Add(package);
        }
        foreach (var tool in VideoTools.Where(item => packages.Contains(item.Package)))
        {
            var alias = Path.Combine(WinGetLinks, $"{tool.Command}.exe");
            if (Current($"tools.{tool.Key}") == tool.Command && File.Exists(alias))
                Remember($"tools.{tool.Key}", alias);
        }
        await LoadDiscovery(force: true);
        Render();
        var checkedTools = discovery.GetProperty("environment").GetProperty("tools");
        var missing = VideoTools.Where(item => packages.Contains(item.Package) &&
            !checkedTools.GetProperty(item.Key).GetProperty("available").GetBoolean()).Select(item => item.Name);
        var missingNames = string.Join(", ", missing);
        Status.Text = missingNames.Length == 0 ? "The requested tools passed detection." :
            $"AKB could not verify {missingNames}. Open the publisher link or browse to the installed executables.";
        if (failed.Count > 0)
            Status.Text += " Windows Package Manager reported an error. Check its source agreements or install from the publisher link.";
    }

    private async Task DownloadWhisper(int size)
    {
        foreach (var read in readFields) read();
        var workspace = await client!.CallAsync("locations", ("draft", draft));
        var destination = Path.Combine(Text(workspace, "workspace"), "models", "ggml-small.en.bin");
        if (MessageBox.Show(this, $"Download and verify the English Whisper model ({size} MiB)? It will be saved to:\n\n{destination}",
            "Download Whisper model", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) != MessageBoxResult.Yes) return;
        Status.Text = "Downloading and verifying the English Whisper model…";
        if (await RunChild(python, ["-m", "akb", "--config", config, "model", "download", "--yes", "--destination", destination]) != 0)
        {
            Status.Text = "Could not verify the download. Check free space and the connection, or browse to an existing model.";
            return;
        }
        Remember("whisper.model", destination);
        Remember("whisper.sha256", "");
        await LoadDiscovery(force: true);
        Render();
        Status.Text = discovery.GetProperty("environment").GetProperty("whisper").GetProperty("verified").GetBoolean()
            ? "Whisper model verified. Save to keep this selection." :
              "The English download verified, but it did not match the selected transcription settings.";
    }

    private static async Task<int> RunChild(string executable, string[] arguments)
    {
        var start = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true };
        foreach (var argument in arguments) start.ArgumentList.Add(argument);
        Process? child;
        try { child = Process.Start(start); }
        catch (System.ComponentModel.Win32Exception) { return -1; }
        if (child is null) return -1;
        using var process = child;
        using var timeout = new CancellationTokenSource(TimeSpan.FromMinutes(20));
        try { await process.WaitForExitAsync(timeout.Token); }
        catch (OperationCanceledException)
        {
            if (!process.HasExited) process.Kill(entireProcessTree: true);
            return -1;
        }
        return process.ExitCode;
    }
}
