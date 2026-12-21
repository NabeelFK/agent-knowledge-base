// Off-screen WPF smoke test. Never show the window or start its onboarding backend.
using System.IO;
using System.Reflection;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using AkbSetup;

internal static class Completion
{
    [STAThread]
    static void Main(string[] args)
    {
        var app = new App();
        app.InitializeComponent();
        const BindingFlags flags = BindingFlags.NonPublic | BindingFlags.Instance;
        var type = typeof(SetupWindow);
        var window = (Window)Activator.CreateInstance(type, flags, null,
            new object[] { "python.exe", "config.toml" }, null)!;
        var root = (FrameworkElement)window.Content;
        var scroll = (ScrollViewer)window.FindName("PageScroll");
        var page = (StackPanel)window.FindName("Page");
        foreach (var semantic in new[] { false, true })
        {
            var result = JsonSerializer.SerializeToElement(new
            {
                initial_setup = semantic, workspace = Environment.CurrentDirectory, pending_actions = Array.Empty<string>(),
                semantic_enabled = semantic, api_providers = Array.Empty<string>(),
                telegram_enabled = true, capture_enabled = false
            });
            var launches = 0;
            Action start = () => launches++;
            type.GetMethod("CompleteSave", flags)!.Invoke(window, new object[] { result, start });
            // Pairing can redraw the page without saving again.
            type.GetMethod("Finish", flags)!.Invoke(window, new object[] { result });
            if (launches != (semantic ? 1 : 0)) throw new Exception("Unexpected tray launch count");
            foreach (var (width, height) in new[] { (680, 460), (988, 704), (1280, 900) })
            {
                var size = new Size(width - 16, height - 39);
                root.Measure(size);
                root.Arrange(new Rect(size));
                root.UpdateLayout();
                var cards = page.Children.OfType<StackPanel>().ToArray();
                StackPanel? Card(string name) => cards.SingleOrDefault(c =>
                    c.Children[0] is TextBlock heading && heading.Text == name);
                var search = Card("Search index");
                var actions = Card("Next steps")!.Children.OfType<WrapPanel>().Single();
                var buttons = actions.Children.OfType<Button>().ToList();
                if ((search != null) != semantic || scroll.ScrollableWidth > 0 ||
                    !buttons.Any(b => Equals(b.Content, "Open AKB Tray")))
                    throw new Exception("Unexpected completion actions or overflow");
                if (search != null)
                {
                    var build = search.Children.OfType<Button>().Single();
                    if (!Equals(build.Content, "Build search index") ||
                        build.TranslatePoint(new Point(0, build.ActualHeight), page).Y >
                        actions.TranslatePoint(new Point(), page).Y)
                        throw new Exception("Search action overlaps next steps");
                    buttons.Add(build);
                }
                foreach (var b in buttons)
                {
                    var x = b.TranslatePoint(new Point(), page).X;
                    if (x < 0 || b.ActualWidth <= 0 || x + b.ActualWidth > page.ActualWidth + 1)
                        throw new Exception("Clipped action");
                }
                Console.WriteLine($"{width}x{height} semantic={semantic} passed");
                if (semantic && args.Length == 1)
                {
                    var image = new RenderTargetBitmap((int)size.Width, (int)size.Height,
                        96, 96, PixelFormats.Pbgra32);
                    image.Render(root);
                    var png = new PngBitmapEncoder();
                    png.Frames.Add(BitmapFrame.Create(image));
                    using var file = File.Create(Path.Combine(args[0], $"completion-{width}.png"));
                    png.Save(file);
                }
            }
        }
    }
}
