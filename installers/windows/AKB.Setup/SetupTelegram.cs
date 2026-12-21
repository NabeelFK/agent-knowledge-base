using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using Microsoft.Win32;

namespace AkbSetup;

public partial class SetupWindow
{
    private void AddTelegram(string ownerId, Action returnToCompletion)
    {
        var minimum = description.GetProperty("recovery_min_length").GetInt32();
        var token = SecretField("Bot token");
        var passphrase = SecretField("Recovery passphrase");
        var repeat = SecretField("Confirm passphrase");
        var accounts = new ComboBox { MaxWidth = 360, HorizontalAlignment = HorizontalAlignment.Left, MinWidth = 224 };
        AutomationProperties.SetName(accounts, "Your Telegram account");
        int generation = 0;
        int discovered = -1;
        bool CurrentAccount() => discovered == generation && accounts.SelectedItem is string;
        var titles = new[] { "Create your bot", "Find your account", "Save a recovery file", "Pair your bot", "Test the connection" };
        var step = 0;
        var paired = false;
        var recoverySaved = false;
        string? policy = null;
        string? recoveryOwner = null;
        var accountMessage = "";
        TextBlock? accountHint = null;
        Action? accountUpdate = null;
        Action? recoveryUpdate = null;

        void Invalidate()
        {
            generation++;
            discovered = -1;
            recoveryOwner = null;
            recoverySaved = false;
            policy = null;
            accountMessage = "";
            if (accountHint is not null) accountHint.Text = "Find your account before continuing.";
            accounts.ItemsSource = null;
            accountUpdate?.Invoke();
        }

        void Leave()
        {
            token.Clear();
            passphrase.Clear();
            repeat.Clear();
            returnToCompletion();
        }

        void RenderStep()
        {
            foreach (var field in new Control[] { token, passphrase, repeat, accounts })
                if (field.Parent is Panel parent) parent.Children.Remove(field);
            Page.Children.Clear();
            PageScroll.ScrollToTop();
            Status.Text = "";
            Cancel.Content = "Close setup";
            Cancel.ClearValue(StyleProperty);
            AddText("Telegram pairing", title: true);
            var stepInfo = Wrapped($"Step {step + 1} of {titles.Length}", 13);
            stepInfo.SetResourceReference(TextBlock.ForegroundProperty, "Muted");
            Page.Children.Add(stepInfo);
            Progress.Text = "Telegram pairing";
            var content = Card(Page, titles[step]);
            var navigation = new WrapPanel { Margin = new(0, 16, 0, 0) };
            var feedback = InlineFeedback(content);

            async Task RunStep(Func<Task> work)
            {
                await Execute(async () =>
                {
                    SetError(feedback, "");
                    try { await work(); }
                    catch (SetupRequestException error)
                    {
                        Status.Text = "";
                        SetError(feedback, RequestFeedback(error));
                    }
                });
            }

            switch (step)
            {
                case 0:
                    AddHelper(content, "Open the verified BotFather account in Telegram. Send /newbot to create your bot. "
                        + "In BotFather, turn off the option that lets people add your bot to groups.");
                    WebLink(content, "Open BotFather", "https://t.me/BotFather");
                    ActionButton(content, "Check an existing pairing", () => _ = RunStep(async () =>
                    {
                        var status = await client!.CallAsync("telegram_status");
                        if (status.GetProperty("paired").GetBoolean() && status.GetProperty("consented").GetBoolean())
                        {
                            paired = true;
                            step = 4;
                            RenderStep();
                        }
                        else SetError(feedback, "No active pairing was found. Continue with your BotFather token.");
                    }));
                    ActionButton(navigation, "I have a bot token", () => { step = 1; RenderStep(); })
                        .Style = (Style)FindResource("Primary");
                    break;
                case 1:
                    AddHelper(content, "Send a private message to your new bot. Enter the token from BotFather to find the account that sent it.");
                    content.Children.Add(RequiredLabel("Bot token", token, true));
                    content.Children.Add(token);
                    var find = ActionButton(content, "Find my account", () => _ = RunStep(async () =>
                    {
                        Invalidate();
                        var request = generation;
                        Status.Text = "Looking for your message…";
                        var ids = await client!.CallAsync("telegram_identify", ("token", token.Password));
                        if (request != generation || step != 1) return;
                        discovered = request;
                        var values = ids.GetProperty("user_ids").EnumerateArray().Select(v => v.ToString()).ToArray();
                        accounts.ItemsSource = values;
                        accounts.SelectedIndex = values.Length == 1 ? 0 : -1;
                        accountMessage = values.Length == 0 ? "No account found. Send a private message and try again."
                            : values.Length == 1 ? "One account found. Check that it is yours." : "Choose your account from the list.";
                        RenderStep();
                    }));
                    content.Children.Add(RequiredLabel("Your Telegram account", accounts, true));
                    content.Children.Add(accounts);
                    AddHelper(content, accountMessage.Length != 0 ? accountMessage :
                        ownerId.Length != 0 ? "Find your account again to confirm that it belongs to this bot." :
                        "Find your account before continuing.");
                    accountHint = content.Children[content.Children.Count - 1] as TextBlock;
                    var next = ActionButton(navigation, "Continue to recovery", () => { step = 2; RenderStep(); });
                    next.Style = (Style)FindResource("Primary");
                    void UpdateAccount()
                    {
                        var hasToken = token.Password.Length != 0;
                        find.IsEnabled = hasToken;
                        next.IsEnabled = hasToken && CurrentAccount();
                        next.ToolTip = "Enter a token and select your account to continue.";
                        ToolTipService.SetShowOnDisabled(next, true);
                    }
                    token.PasswordChanged -= RefreshAccount;
                    token.PasswordChanged += RefreshAccount;
                    accounts.SelectionChanged -= RefreshSelection;
                    accounts.SelectionChanged += RefreshSelection;
                    UpdateAccount();
                    accountUpdate = UpdateAccount;
                    break;
                case 2:
                    AddHelper(content, $"Use the recovery file to recover the key for Telegram items kept encrypted while waiting to be processed. "
                        + $"Use a passphrase of at least {minimum} characters and store it separately from the file.");
                    AddHelper(content, policy is null ? "Read and accept the notice before saving your recovery file." : "Telegram notice accepted.");
                    ActionButton(content, "Read Telegram notice", () => _ = RunStep(async () =>
                    {
                        var notice = await client!.CallAsync("telegram_notice");
                        if (ShowTelegramNotice(notice))
                        {
                            policy = Text(notice, "notice");
                            RenderStep();
                        }
                    }));
                    content.Children.Add(RequiredLabel("Recovery passphrase", passphrase, true));
                    content.Children.Add(passphrase);
                    content.Children.Add(RequiredLabel("Confirm passphrase", repeat, true));
                    content.Children.Add(repeat);
                    var save = ActionButton(navigation, "Save recovery file", () => _ = RunStep(async () =>
                    {
                        if (!CurrentAccount() || accounts.SelectedItem is not string owner || policy is null) return;
                        var dialog = new SaveFileDialog { Title = "Save Telegram recovery file", OverwritePrompt = true };
                        if (dialog.ShowDialog(this) != true) return;
                        Status.Text = "Saving your encrypted recovery file…";
                        await client!.CallAsync("telegram_recovery", ("token", token.Password), ("owner", owner), ("notice", policy),
                            ("file", dialog.FileName), ("passphrase", passphrase.Password));
                        passphrase.Clear();
                        repeat.Clear();
                        recoverySaved = true;
                        recoveryOwner = owner;
                        step = 3;
                        RenderStep();
                    }));
                    save.Style = (Style)FindResource("Primary");
                    void UpdateRecovery()
                    {
                        var acceptable = passphrase.Password.Length >= minimum && passphrase.Password == repeat.Password;
                        save.IsEnabled = acceptable && policy is not null && accounts.SelectedItem is string;
                        save.ToolTip = "Accept the notice and enter matching passphrases before saving.";
                        ToolTipService.SetShowOnDisabled(save, true);
                        SetError(feedback, repeat.Password.Length > 0 && passphrase.Password != repeat.Password
                            ? "Enter the same passphrase in both boxes." : "");
                    }
                    passphrase.PasswordChanged -= RefreshRecovery;
                    repeat.PasswordChanged -= RefreshRecovery;
                    passphrase.PasswordChanged += RefreshRecovery;
                    repeat.PasswordChanged += RefreshRecovery;
                    recoveryUpdate = UpdateRecovery;
                    UpdateRecovery();
                    break;
                case 3:
                    AddHelper(content, "Recovery file saved. Pair your bot with the Telegram account you selected.");
                    var pair = ActionButton(navigation, "Pair bot", () => _ = RunStep(async () =>
                    {
                        Status.Text = "Verifying the bot and pairing your account…";
                        await client!.CallAsync("telegram_pair", ("owner", recoveryOwner), ("token", token.Password));
                        token.Clear();
                        paired = true;
                        step = 4;
                        RenderStep();
                    }));
                    pair.Style = (Style)FindResource("Primary");
                    pair.IsEnabled = CurrentAccount() && recoverySaved && token.Password.Length != 0 &&
                        Equals(accounts.SelectedItem, recoveryOwner);
                    if (!pair.IsEnabled) AddHelper(content, "Check your token and save recovery for the selected account first.");
                    break;
                case 4:
                    AddHelper(content, "The bot is paired. Send a new private message to it. If AKB Tray is already collecting messages, pause it first so Setup can find your test message.");
                    var test = ActionButton(navigation, "Check for a test message", () => _ = RunStep(async () =>
                    {
                        Status.Text = "Checking for a new Telegram message…";
                        var result = await client!.CallAsync("telegram_test");
                        if (result.GetProperty("received").GetInt32() > 0)
                            Status.Text = "Telegram delivered an update. Check your bot’s reply to confirm your capture.";
                        else SetError(feedback, Text(result, "reason_code").Length == 0
                            ? "No new message found. Send a private message and try again."
                            : "Telegram could not finish the check. Wait briefly and try again.");
                    }));
                    test.Style = (Style)FindResource("Primary");
                    test.IsEnabled = paired;
                    break;
            }
            if (step is > 0 and < 4)
                ActionButton(navigation, "Back", () => { step--; RenderStep(); });
            ActionButton(navigation, step == 4 ? "Return to setup summary" : "Finish pairing later", Leave);
            content.Children.Remove(feedback);
            content.Children.Add(feedback);
            Page.Children.Add(navigation);
        }

        void RefreshAccount(object sender, RoutedEventArgs args) => Invalidate();
        void RefreshSelection(object sender, SelectionChangedEventArgs args) => accountUpdate?.Invoke();
        void RefreshRecovery(object sender, RoutedEventArgs args) => recoveryUpdate?.Invoke();
        RenderStep();
    }

    private static PasswordBox SecretField(string accessibleName)
    {
        var field = new PasswordBox { Width = 348, HorizontalAlignment = HorizontalAlignment.Left,
            Margin = new(0, 0, 0, 8) };
        AutomationProperties.SetName(field, accessibleName);
        return field;
    }

    private bool ShowTelegramNotice(JsonElement notice)
    {
        var detail = string.Join("\n\n", notice.EnumerateObject().Where(p => p.Name != "notice")
            .Select(p => p.Value.GetString()));
        var window = new Window { Title = "Telegram notice", Owner = this, Width = 560, Height = 540,
            WindowStartupLocation = WindowStartupLocation.CenterOwner };
        var content = new DockPanel { Margin = new(20) };
        var actions = new WrapPanel { HorizontalAlignment = HorizontalAlignment.Right };
        DockPanel.SetDock(actions, Dock.Bottom);
        var cancel = ActionButton(actions, "Cancel", () => window.DialogResult = false);
        cancel.IsCancel = true;
        var accept = ActionButton(actions, "Accept notice", () => window.DialogResult = true);
        accept.Style = (Style)FindResource("Primary");
        content.Children.Add(actions);
        content.Children.Add(new ScrollViewer { Content = Wrapped(detail),
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto });
        window.Content = content;
        return window.ShowDialog() == true;
    }
}
