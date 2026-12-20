using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using Microsoft.Win32;

namespace AkbSetup;

public partial class ImportWindow : Window
{
    private readonly string python, config;
    private bool busy;
    private bool IsInstagram => Platform.SelectedIndex == 0;

    internal ImportWindow(string python, string config)
    {
        InitializeComponent();
        this.python = python;
        this.config = config;
        Platform.SelectionChanged += (_, _) => { SourceFile.Clear(); UpdatePlatform(); };
        SourceFile.TextChanged += (_, _) => Reset();
        Groups.TextChanged += (_, _) => Reset();
        Since.SelectedDateChanged += (_, _) => Reset();
        Until.SelectedDateChanged += (_, _) => Reset();
        Liked.Click += (_, _) => Reset();
        Closing += (_, args) => args.Cancel = busy;
        UpdatePlatform();
    }

    private void Reset()
    {
        Confirm.IsEnabled = false;
        ImportFeedback.Visibility = Visibility.Collapsed;
    }

    private void UpdatePlatform()
    {
        Reset();
        Instagram.Visibility = IsInstagram ? Visibility.Visible : Visibility.Collapsed;
        Liked.Visibility = IsInstagram ? Visibility.Collapsed : Visibility.Visible;
        Guide.Text = IsInstagram
            ? "Export saved items as JSON from Accounts Center. Unzip the download and select saved_posts.json."
            : "Request your data with activity history in TikTok settings. Select the ZIP, JSON or Favorites TXT file.";
        Help.Content = IsInstagram ? "Instagram export guide" : "TikTok export guide";
    }

    private void OpenGuide(object sender, RoutedEventArgs e)
    {
        var url = IsInstagram ? "https://www.facebook.com/help/instagram/181231772500920"
            : "https://support.tiktok.com/en/account-and-privacy/personalized-ads-and-data/requesting-your-data";
        try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true })?.Dispose(); }
        catch (System.ComponentModel.Win32Exception)
        {
            ImportFeedback.Visibility = Visibility.Visible;
            SetFeedback(ResultTitle, Result, "Could not open the guide", $"Open {url} in your browser.", error: true);
        }
    }

    private void Pick(TextBox target)
    {
        var dialog = new OpenFileDialog { Filter = IsInstagram ? "JSON|*.json" : "TikTok|*.json;*.txt;*.zip" };
        if (dialog.ShowDialog(this) == true) target.Text = dialog.FileName;
    }

    private void Browse(object sender, RoutedEventArgs e) => Pick(SourceFile);
    private void BrowseGroups(object sender, RoutedEventArgs e) => Pick(Groups);
    private async void Preview(object sender, RoutedEventArgs e) => await Run("preview");
    private async void Import(object sender, RoutedEventArgs e) => await Run("import");
    private async void ProcessBatch(object sender, RoutedEventArgs e)
    {
        if (MessageBox.Show(this, $"Process up to {Limit.Text} eligible workspace sources using your saved AI settings? " +
            "Cloud requests may incur charges.", "Process sources", MessageBoxButton.YesNo,
            MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes)
            await Run("process");
    }

    private async Task Run(string action)
    {
        if (busy) return;
        busy = true;
        Inputs.IsEnabled = Batch.IsEnabled = false;
        var processing = action == "process";
        var previewing = action == "preview";
        var feedback = processing ? ProcessFeedback : ImportFeedback;
        var heading = processing ? ProgressTitle : ResultTitle;
        var output = processing ? Progress : Result;
        var indicator = processing ? ProcessBusy : ImportBusy;
        if (!processing) Confirm.IsEnabled = false;
        feedback.Visibility = indicator.Visibility = Visibility.Visible;
        SetFeedback(heading, output, processing ? "Processing workspace batch…" :
            previewing ? "Reading export…" : "Importing saved links…", "");
        feedback.BringIntoView();
        try
        {
            var request = JsonSerializer.Serialize(new {
                action, platform = IsInstagram ? "Instagram" : "TikTok", file = SourceFile.Text,
                collections = Groups.Text, liked = Liked.IsChecked == true,
                since = Since.SelectedDate?.ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture),
                until = Until.SelectedDate?.ToString("yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture),
                limit = new[] { 1, 5, 10 }[Limit.SelectedIndex], download = Download.IsChecked == true
            });
            var start = new ProcessStartInfo(python) {
                WorkingDirectory = Path.GetDirectoryName(python)!, UseShellExecute = false,
                CreateNoWindow = true, RedirectStandardInput = true, RedirectStandardOutput = true,
                StandardInputEncoding = new UTF8Encoding(false)
            };
            foreach (var arg in new[] { "-X", "utf8", "-m", "akb.import_window", config })
                start.ArgumentList.Add(arg);
            using var child = Process.Start(start) ?? throw new IOException();
            await child.StandardInput.WriteLineAsync(request);
            child.StandardInput.Close();
            var json = await child.StandardOutput.ReadToEndAsync();
            await child.WaitForExitAsync();
            if (child.ExitCode != 0) throw new IOException();
            var data = JsonSerializer.Deserialize<JsonElement>(json);
            if (data.TryGetProperty("error", out var error))
                SetFeedback(heading, output, processing ? "Processing stopped" :
                    previewing ? "Preview unavailable" : "Import stopped",
                    error.GetString() ?? "AKB could not finish the request.", error: true);
            else if (processing)
            {
                var failed = data.GetProperty("failed").GetBoolean();
                SetFeedback(heading, output, failed ? "Some sources failed" : "Batch finished",
                    Count(data.GetProperty("attempted").GetInt32(), "source") + " attempted." +
                    (failed ? " Check processing status for details." : ""), error: failed);
            }
            else
            {
                var summary = previewing
                    ? Count(data.GetProperty("parsed").GetInt32(), "saved link") + " recognized. Existing links may merge."
                    : Count(data.GetProperty("inserted").GetInt32(), "link") + " added. " +
                        Count(data.GetProperty("merged").GetInt32(), "existing link") + " updated.";
                var details = new List<string>();
                if (IsInstagram) details.Add(Count(data.GetProperty("collections").GetInt32(), "collection"));
                foreach (var count in data.GetProperty("counts").EnumerateObject())
                    if (count.Value.GetInt32() > 0 && count.Name != "parsed")
                        details.Add($"{count.Value} {count.Name.Replace('_', ' ')}");
                if (details.Count != 0) summary += "\n" + string.Join(", ", details);
                SetFeedback(heading, output, previewing ? "Preview ready" : "Import complete", summary);
                Confirm.IsEnabled = previewing;
            }
        }
        catch (Exception ex) when (ex is IOException or JsonException or System.ComponentModel.Win32Exception)
        {
            SetFeedback(heading, output, "Result unavailable",
                "AKB could not confirm the result. Check your installation and workspace before retrying.", error: true);
        }
        finally
        {
            indicator.Visibility = Visibility.Collapsed;
            busy = false;
            Inputs.IsEnabled = Batch.IsEnabled = true;
            feedback.BringIntoView();
        }
    }

    private static string Count(int count, string singular) => $"{count} {singular}{(count == 1 ? "" : "s")}";

    private static void SetFeedback(TextBlock heading, TextBlock output, string title, string message, bool error = false)
    {
        heading.Text = title;
        heading.SetResourceReference(TextBlock.ForegroundProperty, error ? "ErrorInk" : "Ink");
        output.Text = message;
        output.Visibility = message.Length == 0 ? Visibility.Collapsed : Visibility.Visible;
    }
}
