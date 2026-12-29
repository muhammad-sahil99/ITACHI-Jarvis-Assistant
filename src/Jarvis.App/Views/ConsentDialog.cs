using Jarvis.App.Ui;

namespace Jarvis.App.Views;

/// <summary>
/// J4: first-run consent screen. Shows the real PRIVACY.md and TERMS.md text and
/// lets the user accept or quit. Nothing is pre-ticked; the accept button stays
/// disabled until the user ticks the box.
/// </summary>
internal sealed class ConsentDialog : Form
{
    public bool Accepted { get; private set; }

    public ConsentDialog(string policyVersion, string privacyText, string termsText)
    {
        Text = "JARVIS — privacy policy and terms of use";
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        MinimizeBox = false;
        ClientSize = new Size(760, 620);
        BackColor = Theme.Bg;
        ForeColor = Theme.Text;
        Font = Theme.Base;

        Controls.Add(Theme.MakeLabel("BEFORE YOU START", Theme.Heading, Theme.Text, 22, 16, 420, 30));
        Controls.Add(Theme.MakeLabel($"Privacy policy and terms of use · version {policyVersion}. JARVIS keeps your data on this PC. Read both tabs, then tick the box to continue.", Theme.Small, Theme.Muted, 22, 48, 712, 34));

        var tabs = new TabControl { Left = 20, Top = 86, Width = 720, Height = 410, Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right | AnchorStyles.Bottom };
        tabs.TabPages.Add(MakePage("Privacy policy", privacyText));
        tabs.TabPages.Add(MakePage("Terms of use", termsText));
        Controls.Add(tabs);

        var agree = new CheckBox
        {
            Text = "I have read and accept the privacy policy and the terms of use (version " + policyVersion + ").",
            Left = 22, Top = 510, Width = 700, Height = 24, ForeColor = Theme.Text, BackColor = Theme.Bg, Anchor = AnchorStyles.Left | AnchorStyles.Bottom,
        };
        Controls.Add(agree);

        var accept = new GlowButton("I ACCEPT AND CONTINUE", ButtonKind.Primary, 190) { Left = 430, Top = 554, Enabled = false, Anchor = AnchorStyles.Right | AnchorStyles.Bottom };
        var quit = new GlowButton("QUIT", ButtonKind.Secondary, 100) { Left = 636, Top = 554, Anchor = AnchorStyles.Right | AnchorStyles.Bottom };
        agree.CheckedChanged += (_, _) => accept.Enabled = agree.Checked;
        accept.Click += (_, _) => { Accepted = true; DialogResult = DialogResult.OK; Close(); };
        quit.Click += (_, _) => { DialogResult = DialogResult.Cancel; Close(); };
        CancelButton = quit;
        Controls.Add(accept);
        Controls.Add(quit);
    }

    private static TabPage MakePage(string title, string text)
    {
        var page = new TabPage(title) { BackColor = Theme.Panel, ForeColor = Theme.Text };
        var box = new TextBox
        {
            Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical, BorderStyle = BorderStyle.None,
            Dock = DockStyle.Fill, BackColor = Theme.Panel, ForeColor = Theme.Text, Font = Theme.Base, Text = text.Replace("\r\n", "\n").Replace("\n", "\r\n"),
            Margin = new Padding(8),
        };
        page.Controls.Add(box);
        return page;
    }

    /// <summary>TRUE only when the user ticked the box and pressed the accept button.</summary>
    public static bool Ask(string policyVersion, string privacyText, string termsText)
    {
        using var dialog = new ConsentDialog(policyVersion, privacyText, termsText);
        return dialog.ShowDialog() == DialogResult.OK && dialog.Accepted;
    }
}
