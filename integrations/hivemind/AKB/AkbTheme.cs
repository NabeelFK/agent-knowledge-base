using System.Windows;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Media;
using System.Windows.Shapes;

namespace HiveMind.AKB;

internal enum BadgeTone
{
    Neutral,
    Accent,
    Danger,
}

/// <summary>
/// Stroked 24x24 SVG line-art icons matching HiveMind's native icon language.
/// </summary>
internal static class AkbIcons
{
    // Grounded Monogram on the host's 24-unit grid.
    public const string Brand = "M12 3 L21 16.5 H17.25 L12 8.625 L6.75 16.5 H3 Z M3 18 H21 V21 H3 Z";
    public const string Book = "M4.5,6.5 A2,2 0 0 1 6.5,4.5 H11.5 V19.5 H6.5 A2,2 0 0 1 4.5,17.5 Z M19.5,6.5 A2,2 0 0 0 17.5,4.5 H12.5 V19.5 H17.5 A2,2 0 0 0 19.5,17.5 Z";
    public const string Home = "M4,11 L12,4 L20,11 M6.5,9.5 V19 H17.5 V9.5";
    public const string Inbox = "M4,7 H20 V17 H4 Z M4,13 H8 A2,2 0 0 0 16,13 H20";
    public const string Search = "M11,5 A6,6 0 1 0 11,17 A6,6 0 1 0 11,5 Z M15.5,15.5 L20,20";
    public const string Layers = "M12,4 L20,8.5 L12,13 L4,8.5 Z M4,12.5 L12,17 L20,12.5 M4,16.5 L12,21 L20,16.5";
    public const string Spark = "M12,3 L14.2,9.8 L21,12 L14.2,14.2 L12,21 L9.8,14.2 L3,12 L9.8,9.8 Z";
    public const string Shield = "M12,3.5 L19,6.5 V12 C19,16.5 15.8,19.6 12,21 C8.2,19.6 5,16.5 5,12 V6.5 Z";
    public const string Sliders = "M4,7 H20 M4,12 H20 M4,17 H20 M9,5 V9 M15,10 V14 M11,15 V19";
    public const string Plus = "M12,5 V19 M5,12 H19";
    public const string Refresh = "M19,12 A7,7 0 1 1 16.5,6.6 M19,4 V8.5 H14.5";
    public const string Link = "M10,14 L14,10 M8.5,15.5 L7,17 A3.2,3.2 0 0 1 2.5,12.5 L4,11 M15.5,8.5 L17,7 A3.2,3.2 0 0 1 21.5,11.5 L20,13";
    public const string File = "M7,4 H14 L18,8 V20 H7 Z M14,4 V8 H18";
    public const string TextNote = "M5,6 H19 M5,10.5 H19 M5,15 H14";
    public const string Folder = "M4,7 H10 L12,9 H20 V18 H4 Z";
    public const string Copy = "M9,9 H19 V19 H9 Z M5,15 V5 H15";
    public const string Cpu = "M8,8 H16 V16 H8 Z M10,4 V8 M14,4 V8 M10,16 V20 M14,16 V20 M4,10 H8 M4,14 H8 M16,10 H20 M16,14 H20";
    public const string Alert = "M12,4 L21,19 H3 Z M12,10 V14 M12,16.8 V17.2";
}

/// <summary>
/// Restrained native WPF helpers strictly bound to HiveMind host DynamicResource brush keys.
/// Zero hardcoded light/dark colors (see APP_SPEC.md UI contract).
/// </summary>
internal static class AkbTheme
{
    public const string Surface = "ShellSurfaceBrush";
    public const string Panel = "ShellPanelBrush";
    public const string Border = "ShellBorderBrush";
    public const string Chip = "ShellChipBrush";
    public const string Ink = "ShellInkBrush";
    public const string Text = "ShellTextBrush";
    public const string Muted = "ShellMutedBrush";
    public const string Hint = "ShellHintBrush";
    public const string Accent = "ShellAccentBrush";
    public const string Hover = "ShellHoverBrush";
    public const string Selected = "ShellSelectedBrush";
    public const string Danger = "TDangerBrush";

    public static UIElement CreateIcon(string pathData, double size = 15, string brushKey = Muted, bool filled = false)
    {
        var path = new System.Windows.Shapes.Path
        {
            Data = Geometry.Parse(pathData),
            StrokeThickness = 1.6,
            StrokeStartLineCap = PenLineCap.Round,
            StrokeEndLineCap = PenLineCap.Round,
            StrokeLineJoin = PenLineJoin.Round,
            Stretch = Stretch.Uniform,
            Width = size,
            Height = size,
            VerticalAlignment = VerticalAlignment.Center,
            HorizontalAlignment = HorizontalAlignment.Center,
        };
        path.SetResourceReference(filled ? Shape.FillProperty : Shape.StrokeProperty, brushKey);

        var box = new Viewbox
        {
            Width = size,
            Height = size,
            VerticalAlignment = VerticalAlignment.Center,
            Child = path,
        };
        return box;
    }

    public static Border CreateCard(UIElement child, Thickness? padding = null, string surfaceKey = Surface, double radius = 16)
    {
        var border = new Border
        {
            CornerRadius = new CornerRadius(radius),
            BorderThickness = new Thickness(1),
            Padding = padding ?? new Thickness(20, 16, 20, 16),
            Child = child,
        };
        border.SetResourceReference(System.Windows.Controls.Border.BackgroundProperty, surfaceKey);
        border.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, Border);
        return border;
    }

    public static Border CreateBadge(string text, BadgeTone tone = BadgeTone.Neutral, bool showDot = true)
    {
        var row = new StackPanel
        {
            Orientation = Orientation.Horizontal,
            VerticalAlignment = VerticalAlignment.Center,
        };

        var fgKey = tone switch
        {
            BadgeTone.Accent => Accent,
            BadgeTone.Danger => Danger,
            _ => Muted,
        };
        var bgKey = tone == BadgeTone.Accent ? Selected : Chip;
        var borderKey = tone switch
        {
            BadgeTone.Accent => Accent,
            BadgeTone.Danger => Danger,
            _ => Border,
        };

        if (showDot)
        {
            var dot = new Ellipse
            {
                Width = 7,
                Height = 7,
                Margin = new Thickness(0, 0, 6, 0),
                VerticalAlignment = VerticalAlignment.Center,
            };
            dot.SetResourceReference(Shape.FillProperty, fgKey);
            row.Children.Add(dot);
        }

        var label = new TextBlock
        {
            Text = text,
            FontSize = 11.5,
            FontWeight = FontWeights.Medium,
            VerticalAlignment = VerticalAlignment.Center,
        };
        label.SetResourceReference(TextBlock.ForegroundProperty, tone == BadgeTone.Neutral ? Text : fgKey);
        row.Children.Add(label);

        var pill = new Border
        {
            CornerRadius = new CornerRadius(11),
            BorderThickness = new Thickness(1),
            Padding = new Thickness(10, 4, 10, 4),
            Margin = new Thickness(0, 0, 6, 6),
            VerticalAlignment = VerticalAlignment.Center,
            Child = row,
        };
        pill.SetResourceReference(System.Windows.Controls.Border.BackgroundProperty, bgKey);
        pill.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, borderKey);
        return pill;
    }

    public static Border CreateChip(string text, string? foregroundKey = null)
        => CreateBadge(text, foregroundKey == Accent ? BadgeTone.Accent : (foregroundKey == Danger ? BadgeTone.Danger : BadgeTone.Neutral), showDot: false);

    public static Border CreateStatTile(string iconPath, string label, out TextBlock valueBlock, string? tooltip = null)
    {
        var header = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 0, 0, 8) };
        var icon = CreateIcon(iconPath, 15, Muted);
        var caption = new TextBlock
        {
            Text = label,
            FontSize = 11.5,
            FontWeight = FontWeights.Medium,
            Margin = new Thickness(7, 0, 0, 0),
            VerticalAlignment = VerticalAlignment.Center,
        };
        caption.SetResourceReference(TextBlock.ForegroundProperty, Muted);
        header.Children.Add(icon);
        header.Children.Add(caption);

        valueBlock = new TextBlock
        {
            Text = "—",
            FontSize = 22,
            FontWeight = FontWeights.SemiBold,
        };
        valueBlock.SetResourceReference(TextBlock.ForegroundProperty, Ink);

        var body = new StackPanel();
        body.Children.Add(header);
        body.Children.Add(valueBlock);

        var card = CreateCard(body, new Thickness(16, 14, 16, 14), Panel, radius: 14);
        card.MinWidth = 135;
        card.Margin = new Thickness(0, 0, 10, 10);
        if (!string.IsNullOrWhiteSpace(tooltip))
        {
            card.ToolTip = tooltip;
        }
        return card;
    }

    public static TextBlock CreateHeading(string text, double size = 24)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = size,
            FontWeight = FontWeights.SemiBold,
            TextWrapping = TextWrapping.Wrap,
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, Ink);
        return tb;
    }

    public static StackPanel CreateSectionHeader(string title, string? subtitle = null, string? iconPath = null)
    {
        var wrapper = new StackPanel { Margin = new Thickness(0, 0, 0, 10) };
        var titleRow = new StackPanel { Orientation = Orientation.Horizontal };
        if (!string.IsNullOrWhiteSpace(iconPath))
        {
            var icon = CreateIcon(iconPath, 16, Accent);
            var holder = new Border { Margin = new Thickness(0, 0, 8, 0), Child = icon, VerticalAlignment = VerticalAlignment.Center };
            titleRow.Children.Add(holder);
        }

        var heading = new TextBlock
        {
            Text = title,
            FontSize = 14.5,
            FontWeight = FontWeights.SemiBold,
            TextWrapping = TextWrapping.Wrap,
            VerticalAlignment = VerticalAlignment.Center,
        };
        heading.SetResourceReference(TextBlock.ForegroundProperty, Ink);
        titleRow.Children.Add(heading);
        wrapper.Children.Add(titleRow);

        if (!string.IsNullOrWhiteSpace(subtitle))
        {
            var sub = CreateBody(subtitle, muted: true, size: 11.5);
            sub.Margin = new Thickness(0, 3, 0, 0);
            wrapper.Children.Add(sub);
        }

        return wrapper;
    }

    public static TextBlock CreateSectionTitle(string text)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = 14.5,
            FontWeight = FontWeights.SemiBold,
            Margin = new Thickness(0, 0, 0, 8),
            TextWrapping = TextWrapping.Wrap,
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, Ink);
        return tb;
    }

    public static TextBlock CreateBody(string text, bool muted = false, double size = 12)
    {
        var tb = new TextBlock
        {
            Text = text,
            FontSize = size,
            TextWrapping = TextWrapping.Wrap,
        };
        tb.SetResourceReference(TextBlock.ForegroundProperty, muted ? Muted : Text);
        return tb;
    }

    public static FrameworkElement CreateInputWithPlaceholder(
        string placeholder,
        out TextBox textBox,
        string initialText = "",
        bool multiline = false,
        double minHeight = 36,
        double maxWidth = double.PositiveInfinity)
    {
        var box = new TextBox
        {
            Text = initialText,
            FontSize = 12.5,
            Padding = new Thickness(12, 8, 12, 8),
            MinHeight = minHeight,
            AcceptsReturn = multiline,
            TextWrapping = multiline ? TextWrapping.Wrap : TextWrapping.NoWrap,
            VerticalScrollBarVisibility = multiline ? ScrollBarVisibility.Auto : ScrollBarVisibility.Disabled,
            BorderThickness = new Thickness(0),
            Background = Brushes.Transparent,
            VerticalContentAlignment = multiline ? VerticalAlignment.Top : VerticalAlignment.Center,
        };
        box.SetResourceReference(Control.ForegroundProperty, Text);
        box.SetResourceReference(TextBox.CaretBrushProperty, Ink);

        var hint = new TextBlock
        {
            Text = placeholder,
            FontSize = 12.5,
            Margin = new Thickness(14, multiline ? 9 : 0, 12, 0),
            VerticalAlignment = multiline ? VerticalAlignment.Top : VerticalAlignment.Center,
            IsHitTestVisible = false,
            TextTrimming = TextTrimming.CharacterEllipsis,
            Visibility = string.IsNullOrEmpty(initialText) ? Visibility.Visible : Visibility.Collapsed,
        };
        hint.SetResourceReference(TextBlock.ForegroundProperty, Hint);

        box.TextChanged += (_, _) =>
        {
            hint.Visibility = string.IsNullOrEmpty(box.Text) ? Visibility.Visible : Visibility.Collapsed;
        };

        var grid = new Grid();
        grid.Children.Add(hint);
        grid.Children.Add(box);

        var shell = new Border
        {
            CornerRadius = new CornerRadius(14),
            BorderThickness = new Thickness(1),
            Child = grid,
        };
        if (!double.IsPositiveInfinity(maxWidth))
        {
            shell.MaxWidth = maxWidth;
        }
        shell.SetResourceReference(System.Windows.Controls.Border.BackgroundProperty, Panel);
        shell.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, Border);

        box.GotKeyboardFocus += (_, _) => shell.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, Accent);
        box.LostKeyboardFocus += (_, _) => shell.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, Border);

        textBox = box;
        return shell;
    }

    public static StackPanel CreateLabeledField(
        string label,
        string placeholder,
        out TextBox textBox,
        string initialText = "",
        bool multiline = false,
        double minHeight = 36,
        string? helpText = null,
        Button? trailingAction = null)
    {
        var field = new StackPanel { Margin = new Thickness(0, 0, 0, 12) };
        var lbl = new TextBlock
        {
            Text = label,
            FontSize = 12,
            FontWeight = FontWeights.Medium,
            Margin = new Thickness(2, 0, 0, 5),
        };
        lbl.SetResourceReference(TextBlock.ForegroundProperty, Text);
        field.Children.Add(lbl);

        var inputControl = CreateInputWithPlaceholder(placeholder, out textBox, initialText, multiline, minHeight);
        if (trailingAction is not null)
        {
            var dock = new DockPanel();
            trailingAction.Margin = new Thickness(8, 0, 0, 0);
            DockPanel.SetDock(trailingAction, Dock.Right);
            dock.Children.Add(trailingAction);
            dock.Children.Add(inputControl);
            field.Children.Add(dock);
        }
        else
        {
            field.Children.Add(inputControl);
        }

        if (!string.IsNullOrWhiteSpace(helpText))
        {
            var help = CreateBody(helpText, muted: true, size: 11);
            help.Margin = new Thickness(2, 4, 0, 0);
            field.Children.Add(help);
        }

        return field;
    }

    public static Button CreateButton(
        string label,
        RoutedEventHandler onClick,
        bool primary = false,
        bool danger = false,
        string? iconPath = null,
        string? tooltip = null)
    {
        object buttonContent;
        var fgKey = danger ? Danger : (primary ? Accent : Text);
        if (!string.IsNullOrWhiteSpace(iconPath))
        {
            var row = new StackPanel { Orientation = Orientation.Horizontal, VerticalAlignment = VerticalAlignment.Center };
            row.Children.Add(new Border { Margin = new Thickness(0, 0, 6, 0), Child = CreateIcon(iconPath, 14, fgKey) });
            row.Children.Add(new TextBlock { Text = label, VerticalAlignment = VerticalAlignment.Center });
            buttonContent = row;
        }
        else
        {
            buttonContent = label;
        }

        var btn = new Button
        {
            Content = buttonContent,
            FontSize = 12,
            FontWeight = primary ? FontWeights.SemiBold : FontWeights.Medium,
            Padding = new Thickness(14, 8, 14, 8),
            Margin = new Thickness(0, 0, 8, 6),
            BorderThickness = new Thickness(1),
            Cursor = Cursors.Hand,
        };
        if (!string.IsNullOrWhiteSpace(tooltip))
        {
            btn.ToolTip = tooltip;
        }

        var template = new ControlTemplate(typeof(Button));
        var borderFactory = new FrameworkElementFactory(typeof(Border), "chrome");
        borderFactory.SetValue(System.Windows.Controls.Border.CornerRadiusProperty, new CornerRadius(14));
        borderFactory.SetValue(System.Windows.Controls.Border.BorderThicknessProperty, new Thickness(1));
        borderFactory.SetBinding(System.Windows.Controls.Border.BackgroundProperty, new Binding("Background") { RelativeSource = RelativeSource.TemplatedParent });
        borderFactory.SetBinding(System.Windows.Controls.Border.BorderBrushProperty, new Binding("BorderBrush") { RelativeSource = RelativeSource.TemplatedParent });
        borderFactory.SetBinding(System.Windows.Controls.Border.PaddingProperty, new Binding("Padding") { RelativeSource = RelativeSource.TemplatedParent });

        var presenterFactory = new FrameworkElementFactory(typeof(ContentPresenter));
        presenterFactory.SetValue(FrameworkElement.HorizontalAlignmentProperty, HorizontalAlignment.Center);
        presenterFactory.SetValue(FrameworkElement.VerticalAlignmentProperty, VerticalAlignment.Center);
        borderFactory.AppendChild(presenterFactory);
        template.VisualTree = borderFactory;

        var hoverTrigger = new Trigger { Property = UIElement.IsMouseOverProperty, Value = true };
        hoverTrigger.Setters.Add(new Setter(System.Windows.Controls.Border.BackgroundProperty, new DynamicResourceExtension(Hover), "chrome"));
        template.Triggers.Add(hoverTrigger);

        var disabledTrigger = new Trigger { Property = UIElement.IsEnabledProperty, Value = false };
        disabledTrigger.Setters.Add(new Setter(UIElement.OpacityProperty, 0.42));
        template.Triggers.Add(disabledTrigger);

        btn.Template = template;

        if (danger)
        {
            btn.SetResourceReference(Control.BackgroundProperty, Chip);
            btn.SetResourceReference(Control.ForegroundProperty, Danger);
            btn.SetResourceReference(Control.BorderBrushProperty, Danger);
        }
        else if (primary)
        {
            btn.SetResourceReference(Control.BackgroundProperty, Selected);
            btn.SetResourceReference(Control.ForegroundProperty, Accent);
            btn.SetResourceReference(Control.BorderBrushProperty, Accent);
        }
        else
        {
            btn.SetResourceReference(Control.BackgroundProperty, Chip);
            btn.SetResourceReference(Control.ForegroundProperty, Text);
            btn.SetResourceReference(Control.BorderBrushProperty, Border);
        }

        btn.Click += onClick;
        return btn;
    }

    public static Button CreateNavButton(string label, string iconPath, RoutedEventHandler onClick)
    {
        var btn = CreateButton(label, onClick, primary: false, iconPath: iconPath);
        btn.Padding = new Thickness(12, 7, 12, 7);
        btn.Margin = new Thickness(0, 0, 6, 6);
        return btn;
    }

    public static void SetNavSelected(Button btn, bool selected)
    {
        btn.SetResourceReference(Control.BackgroundProperty, selected ? Selected : Chip);
        btn.SetResourceReference(Control.ForegroundProperty, selected ? Accent : Text);
        btn.SetResourceReference(Control.BorderBrushProperty, selected ? Accent : Border);
        btn.FontWeight = selected ? FontWeights.SemiBold : FontWeights.Medium;
    }

    public static Border CreateSegmentedSelector(
        IReadOnlyList<(string Key, string Label, string? Icon)> options,
        string initialKey,
        Action<string> onChanged,
        out Action<string> setSelected)
    {
        var wrap = new WrapPanel();
        var buttons = new Dictionary<string, Button>(StringComparer.OrdinalIgnoreCase);

        void Apply(string key)
        {
            foreach (var kv in buttons)
            {
                var active = string.Equals(kv.Key, key, StringComparison.OrdinalIgnoreCase);
                kv.Value.SetResourceReference(Control.BackgroundProperty, active ? Selected : Panel);
                kv.Value.SetResourceReference(Control.ForegroundProperty, active ? Accent : Text);
                kv.Value.SetResourceReference(Control.BorderBrushProperty, active ? Accent : Panel);
                kv.Value.FontWeight = active ? FontWeights.SemiBold : FontWeights.Medium;
            }
        }

        foreach (var (key, label, icon) in options)
        {
            var captured = key;
            var btn = CreateButton(label, (_, _) =>
            {
                Apply(captured);
                onChanged(captured);
            }, iconPath: icon);
            btn.Padding = new Thickness(12, 6, 12, 6);
            btn.Margin = new Thickness(2);
            buttons[captured] = btn;
            wrap.Children.Add(btn);
        }

        Apply(initialKey);
        setSelected = Apply;

        var container = new Border
        {
            CornerRadius = new CornerRadius(14),
            BorderThickness = new Thickness(1),
            Padding = new Thickness(3),
            HorizontalAlignment = HorizontalAlignment.Left,
            Child = wrap,
        };
        container.SetResourceReference(System.Windows.Controls.Border.BackgroundProperty, Panel);
        container.SetResourceReference(System.Windows.Controls.Border.BorderBrushProperty, Border);
        return container;
    }

    public static Border CreateExpander(string header, UIElement content, bool expanded = false)
    {
        var headerText = new TextBlock
        {
            Text = header,
            FontSize = 12.5,
            FontWeight = FontWeights.Medium,
        };
        headerText.SetResourceReference(TextBlock.ForegroundProperty, Text);

        var inner = new Border
        {
            Margin = new Thickness(0, 10, 0, 0),
            Child = content,
        };

        var exp = new Expander
        {
            Header = headerText,
            IsExpanded = expanded,
            Content = inner,
        };
        exp.SetResourceReference(Control.ForegroundProperty, Muted);

        return CreateCard(exp, new Thickness(16, 12, 16, 12), Panel, radius: 14);
    }

    public static Border CreateEmptyState(string iconPath, string title, string message, Button? action = null)
    {
        var stack = new StackPanel
        {
            HorizontalAlignment = HorizontalAlignment.Center,
            Margin = new Thickness(16, 18, 16, 18),
            MaxWidth = 420,
        };
        stack.Children.Add(new Border
        {
            HorizontalAlignment = HorizontalAlignment.Center,
            Margin = new Thickness(0, 0, 0, 10),
            Child = CreateIcon(iconPath, 26, Muted),
        });

        var heading = CreateSectionTitle(title);
        heading.HorizontalAlignment = HorizontalAlignment.Center;
        heading.TextAlignment = TextAlignment.Center;
        heading.Margin = new Thickness(0, 0, 0, 5);
        stack.Children.Add(heading);

        var body = CreateBody(message, muted: true, size: 12);
        body.TextAlignment = TextAlignment.Center;
        stack.Children.Add(body);

        if (action is not null)
        {
            action.HorizontalAlignment = HorizontalAlignment.Center;
            action.Margin = new Thickness(0, 12, 0, 0);
            stack.Children.Add(action);
        }

        return CreateCard(stack, new Thickness(20, 16, 20, 16), Panel, radius: 14);
    }

    public static Border CreateDivider()
    {
        var line = new Border
        {
            Height = 1,
            Margin = new Thickness(0, 12, 0, 12),
        };
        line.SetResourceReference(System.Windows.Controls.Border.BackgroundProperty, Border);
        return line;
    }
}
