using System.IO;
using System.Windows;

namespace AkbSetup;

public partial class App : Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        if (SystemParameters.HighContrast)
        {
            Resources["Ink"] = SystemColors.WindowTextBrush;
            Resources["Muted"] = SystemColors.WindowTextBrush;
            Resources["Paper"] = SystemColors.WindowBrush;
            Resources["Panel"] = SystemColors.WindowBrush;
            Resources["Outline"] = SystemColors.WindowTextBrush;
            Resources["Accent"] = SystemColors.HighlightBrush;
            Resources["AccentText"] = SystemColors.HighlightTextBrush;
            Resources["Tint"] = SystemColors.ControlBrush;
            Resources["ErrorInk"] = SystemColors.WindowTextBrush;
        }
        var python = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "..", "runtime", "python.exe"));
        var config = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "AKB", "config.toml");
        for (var i = 0; i + 1 < e.Args.Length; i += 2)
        {
            if (e.Args[i] == "--python") python = Path.GetFullPath(e.Args[i + 1]);
            if (e.Args[i] == "--config") config = Path.GetFullPath(e.Args[i + 1]);
        }
        if (e.Args.Contains("--import")) new ImportWindow(python, config).Show();
        else if (e.Args.Contains("--update")) new UpdateWindow(python, config).Show();
        else new SetupWindow(python, config).Show();
    }
}
