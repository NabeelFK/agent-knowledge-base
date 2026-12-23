# Capture from your computer

Save what you find while browsing with the **Send to AKB** button, or with a command. On the computer that runs AKB, the button writes a small file to a folder and AKB collects it. There is no account, no server and no open network port.

| Where you are | Use |
| --- | --- |
| Chrome, Edge or Brave on the computer that runs AKB | [The browser button](#add-the-browser-button) |
| Another browser or program on that computer | [A command](#without-the-button) |
| Another computer | [Experimental Telegram capture](#from-another-computer) |

## Add the browser button

For the [release ZIP](https://github.com/NabeelFK/agent-knowledge-base/releases/tag/v0.1.3), extract the browser extension to a permanent folder. Select the folder containing `manifest.json` when loading it unpacked. Chrome 123 or a compatible Chromium browser is required.

The button comes with [AKB](installation.md#quick-installation-by-operating-system). Install a supported browser on the same computer and open its normal profile. [Chrome download](https://www.google.com/chrome/) · [Edge download](https://www.microsoft.com/edge/download) · [Brave download](https://brave.com/download/). Run this command to find the extension folder in your AKB installation:

```text
akb capture browser
```

1. Open `chrome://extensions` in Chrome, `edge://extensions` in Edge or `brave://extensions` in Brave, and turn on **Developer mode**.
2. Choose **Load unpacked** and select the folder that the command shows.
3. Pin **Send to AKB** to the toolbar if you want it always visible.
4. Right-click the button, choose **Options**, and choose **Save**. This creates the folder `AKB Capture` in your browser's download folder and shows its full path.
5. Copy the command from that page and run it once in a terminal, so that AKB collects from the same folder. It looks like this:

   ```text
   akb config set capture.directory "C:/Users/you/Downloads/AKB Capture"
   ```

The button also works without opening its options. It then saves to `AKB Capture` in your download folder.

For a first capture, open `https://example.com/` and select **Send to AKB**. After the button shows **OK**, run `akb capture scan` and check `akb inbox list` using the same config as the folder setup. If the browser asks where to save the capture, keep the file in the AKB capture folder.

### Choose another folder

Under **Options**, enter another folder inside your downloads, such as `Work/AKB Capture`, and choose **Save**. **Reset to default** returns to `AKB Capture`. After either, run the new command that the page shows, because AKB keeps collecting from the folder it was told. Captures that are still in the old folder stay there. Move them to the new one, or collect them before you switch.

Browsers let an extension save only inside their download folder, so the page does not accept a full path such as `D:/AKB`. To save somewhere else, change the download folder in your browser's own settings, then choose **Save** on the options page again. That moves all your downloads, not only captures.

AKB itself can collect from any folder on your computer outside its workspace. It has one capture folder at a time. If you already use one for your own scripts, let them write to the new folder too.

`akb queue watch` then collects new files whenever it looks for work. Without the monitor, run `akb capture scan`. [What happens to a file](capture.md#what-happens-to-a-file)

After you update AKB, choose the reload symbol on the extension's card. If AKB moved to another folder, for example with a new Python version, load it again from the folder that `akb capture browser` shows.

## Use it

| You do | AKB receives |
| --- | --- |
| Click the button | The address and title of the page |
| Right-click a page, **Send this page to AKB** | The same |
| Right-click a link, **Send this link to AKB** | The address of the link |
| Select text, right-click, **Send the selected text to AKB** | The text, with the address of the page as a note |

The button shows **OK** when the file is saved. This means saved, not processed. **!** means nothing was saved, for example on a settings page.

- **Instagram and TikTok:** open the post itself, or right-click its link. In a feed, the address in the browser is often the feed and not the video. Whether AKB downloads the video depends on your settings. [Videos from Instagram and TikTok](capture.md#videos-from-instagram-and-tiktok)
- **Articles and other pages:** AKB does not fetch web pages. The page becomes a reference with its address. To keep what it says, select the text and send that.
- **The same page twice:** AKB keeps one source.

## What the button can do

It sees the address, title or selection only when you click it or choose one of its menu entries. It cannot read pages in the background, has no access to your browsing history, and does not run in private windows. It makes no network requests. Its only output is a file in the folder you chose, and it removes its own entry from the browser's download list when the file is saved. Choosing **Save** in the options writes a small check file to find the folder's path and deletes it at once. The folder name and path stay in this browser.

An address can contain private parts, such as an access key in a link that someone shared with you. The file and AKB's database store the address, so send public pages.

## Without the button

```text
akb inbox add https://github.com/owner/repo
```

This adds a link directly to the [inbox](inbox.md), from any browser. Programs and scripts can also write [capture files](capture.md#write-a-client).

## From another computer

Send the link to your own bot in Telegram's desktop app or web version, the same way as [from your phone](mobile.md). Links are handled the same way on every device. You can also create a file there with `akb capture create`, bring it over on a USB drive, and submit it with `akb capture import <file>`.

## If something does not arrive

- **The browser asks where to save every file.** Its setting to ask before each download is on. Keep the suggested folder and name, or turn the setting off.
- **The button shows OK, but AKB has nothing.** Run `akb capture status` and compare its folder with the one under **Options**. They must be the same. If you changed your browser's download folder, choose **Save** there and run the new command. Check that the monitor runs, or run `akb capture scan`.
- **A file waits or is refused.** [Fix a capture that does not arrive](capture.md#fix-a-capture-that-does-not-arrive)

## Limitations

- The button supports Chrome, Edge and Brave. Firefox and Safari are not supported.
- It can save only inside the browser's download folder. [Choose another folder](#choose-another-folder)
- It is not in an extension store, so you load it yourself and the browser may remind you that Developer mode is on. A browser managed by an organization can block this.
- It saves addresses and text, not images, files or whole pages.
