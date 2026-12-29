using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

/// <summary>H7: app lock dialogs. Unlock with password; recovery code resets the password and shows a new code once.</summary>
public sealed class LockDialog : Form
{
    private readonly AppRuntime _runtime;
    private readonly TextBox _password = new() { UseSystemPasswordChar = true, Width = 420, MaxLength = 128 };
    private readonly TextBox _code = new() { Width = 420, MaxLength = 80, PlaceholderText = "XXXX-XXXX-XXXX-XXXX" };
    private readonly TextBox _newPassword = new() { UseSystemPasswordChar = true, Width = 420, MaxLength = 128 };
    private readonly Label _message = Theme.MakeLabel("", Theme.Small, Theme.Amber);
    private readonly Panel _recoveryPanel = new() { BackColor = Theme.Bg, Visible = false };

    private LockDialog(AppRuntime runtime)
    {
        _runtime = runtime;
        Text = "JARVIS — app lock";
        BackColor = Theme.Bg;
        ForeColor = Theme.Text;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        StartPosition = FormStartPosition.CenterScreen;
        MaximizeBox = false;
        MinimizeBox = false;
        ShowInTaskbar = false;
        ClientSize = new Size(520, 380);
        Padding = new Padding(20);

        var title = Theme.MakeLabel("JARVIS IS LOCKED", Theme.Bold, Theme.Text, 0, 0, 460, 26);
        var hint = Theme.MakeLabel("Enter your password to open the cockpit.", Theme.Small, Theme.Muted, 0, 30, 470, 20);
        var passwordLabel = Theme.MakeLabel("Password", Theme.SmallBold, Theme.Dim, 0, 62, 200, 18);
        _password.Location = new Point(0, 82);
        _password.BackColor = Theme.PanelAlt;
        _password.ForeColor = Theme.Text;
        _password.BorderStyle = BorderStyle.FixedSingle;
        _password.Font = Theme.Base;
        var unlock = new GlowButton("UNLOCK", ButtonKind.Primary, 130) { Location = new Point(0, 122) };
        var quit = new GlowButton("QUIT", ButtonKind.Danger, 90) { Location = new Point(142, 122) };
        var recovery = new GlowButton("USE RECOVERY CODE", ButtonKind.Secondary, 200) { Location = new Point(244, 122) };
        _message.Location = new Point(0, 164);
        _message.Size = new Size(470, 36);

        _recoveryPanel.Location = new Point(0, 206);
        _recoveryPanel.Size = new Size(470, 150);
        var recoveryHint = Theme.MakeLabel("Recovery code and a new password:", Theme.SmallBold, Theme.Dim, 0, 0, 460, 18);
        _code.Location = new Point(0, 22);
        _code.BackColor = Theme.PanelAlt;
        _code.ForeColor = Theme.Text;
        _code.BorderStyle = BorderStyle.FixedSingle;
        _code.Font = Theme.Base;
        var newLabel = Theme.MakeLabel("New password (10+ characters)", Theme.SmallBold, Theme.Dim, 0, 56, 300, 18);
        _newPassword.Location = new Point(0, 76);
        _newPassword.BackColor = Theme.PanelAlt;
        _newPassword.ForeColor = Theme.Text;
        _newPassword.BorderStyle = BorderStyle.FixedSingle;
        _newPassword.Font = Theme.Base;
        var recover = new GlowButton("RECOVER", ButtonKind.Primary, 130) { Location = new Point(0, 114) };
        _recoveryPanel.Controls.AddRange(new Control[] { recoveryHint, _code, newLabel, _newPassword, recover });

        Controls.AddRange(new Control[] { title, hint, passwordLabel, _password, unlock, quit, recovery, _message, _recoveryPanel });

        unlock.Click += (_, _) => TryUnlock();
        _password.KeyDown += (_, e) => { if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; TryUnlock(); } };
        quit.Click += (_, _) => { DialogResult = DialogResult.Cancel; Close(); };
        recovery.Click += (_, _) => { _recoveryPanel.Visible = !_recoveryPanel.Visible; _message.Text = ""; _code.Focus(); };
        recover.Click += (_, _) => TryRecover();
        Shown += (_, _) => _password.Focus();
        FormClosing += (_, e) => { if (DialogResult != DialogResult.OK) DialogResult = DialogResult.Cancel; };
    }

    /// <summary>Show the unlock form. Returns true only when the sidecar accepted the password or recovery code.</summary>
    public static bool Unlock(AppRuntime runtime)
    {
        using var dialog = new LockDialog(runtime);
        return dialog.ShowDialog() == DialogResult.OK;
    }

    private void TryUnlock()
    {
        _message.Text = "";
        try
        {
            var data = _runtime.Bridge.CallAsync("lock.unlock", new Dictionary<string, object?> { ["password"] = _password.Text }, TimeSpan.FromSeconds(30)).GetAwaiter().GetResult();
            bool ok = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("unlocked", out var u) && u.ValueKind == JsonValueKind.True;
            if (!ok) { _message.Text = "The lock did not accept the password."; return; }
            DialogResult = DialogResult.OK;
            Close();
        }
        catch (BridgeException e)
        {
            _message.Text = e.Message;
            _password.SelectAll();
            _password.Focus();
        }
        catch (Exception e)
        {
            _message.Text = "The lock check failed: " + e.Message;
        }
    }

    private void TryRecover()
    {
        _message.Text = "";
        try
        {
            var data = _runtime.Bridge.CallAsync("lock.recover", new Dictionary<string, object?>
            {
                ["recovery_code"] = _code.Text, ["new_password"] = _newPassword.Text,
            }, TimeSpan.FromSeconds(30)).GetAwaiter().GetResult();
            bool ok = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("unlocked", out var u) && u.ValueKind == JsonValueKind.True;
            if (!ok) { _message.Text = "The recovery code was not accepted."; return; }
            string code = data.TryGetProperty("recovery_code", out var c) && c.ValueKind == JsonValueKind.String ? c.GetString() ?? "" : "";
            if (code.Length > 0)
                MessageBox.Show(this, "Your password was replaced.\r\n\r\nNew recovery code (shown once, write it down):\r\n" + code + "\r\n\r\nIt is stored only as a hash and cannot be shown again.", "JARVIS — recovery", MessageBoxButtons.OK, MessageBoxIcon.Information);
            _code.Text = "";
            _newPassword.Text = "";
            DialogResult = DialogResult.OK;
            Close();
        }
        catch (BridgeException e)
        {
            _message.Text = e.Message;
        }
        catch (Exception e)
        {
            _message.Text = "Recovery failed: " + e.Message;
        }
    }

    /// <summary>Ask for the current password (turn off app lock). Returns null on cancel.</summary>
    public static string? AskPassword(string title, string hint)
    {
        using var form = SmallDialog(title, hint, null);
        var input = (TextBox)form.Tag!;
        return form.ShowDialog() == DialogResult.OK ? input.Text : null;
    }

    /// <summary>Ask for a new password twice. Returns null on cancel; the caller shows the sidecar error for a weak password.</summary>
    public static string? AskNewPassword()
    {
        TextBox? second = null;
        using var form = SmallDialog("Set up app lock", "Choose a password of 10 to 128 characters.", first =>
        {
            if (first.Text.Length < 10 || second is null || first.Text != second.Text)
            {
                var owner = Form.ActiveForm;
                if (owner is not null) MessageBox.Show(owner, "The password must have 10+ characters and both boxes must match.", "JARVIS — app lock", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                else MessageBox.Show("The password must have 10+ characters and both boxes must match.", "JARVIS — app lock", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return false;
            }
            return true;
        });
        var firstBox = (TextBox)form.Tag!;
        second = new TextBox { UseSystemPasswordChar = true, Location = new Point(20, 84), Width = 360, MaxLength = 128, BackColor = Theme.PanelAlt, ForeColor = Theme.Text, BorderStyle = BorderStyle.FixedSingle, Font = Theme.Base, PlaceholderText = "Repeat password" };
        form.Controls.Add(second);
        form.ClientSize = new Size(400, 190);
        return form.ShowDialog() == DialogResult.OK ? firstBox.Text : null;
    }

    private static Form SmallDialog(string title, string hint, Func<TextBox, bool>? validate)
    {
        var form = new Form
        {
            Text = title, BackColor = Theme.Bg, ForeColor = Theme.Text, FormBorderStyle = FormBorderStyle.FixedDialog,
            StartPosition = FormStartPosition.CenterParent, MaximizeBox = false, MinimizeBox = false, ShowInTaskbar = false,
            ClientSize = new Size(400, 150), Padding = new Padding(20),
        };
        var label = Theme.MakeLabel(hint, Theme.Small, Theme.Muted, 20, 16, 360, 30);
        var input = new TextBox { UseSystemPasswordChar = true, Location = new Point(20, 52), Width = 360, MaxLength = 128, BackColor = Theme.PanelAlt, ForeColor = Theme.Text, BorderStyle = BorderStyle.FixedSingle, Font = Theme.Base };
        var ok = new GlowButton("OK", ButtonKind.Primary, 90) { Location = new Point(290, 96) };
        var cancel = new GlowButton("CANCEL", ButtonKind.Secondary, 90) { Location = new Point(190, 96) };
        ok.Click += (_, _) =>
        {
            if (validate is not null && !validate(input)) return;
            form.DialogResult = DialogResult.OK;
            form.Close();
        };
        cancel.Click += (_, _) => { form.DialogResult = DialogResult.Cancel; form.Close(); };
        form.AcceptButton = ok;
        form.CancelButton = cancel;
        form.Tag = input;
        form.Controls.AddRange(new Control[] { label, input, ok, cancel });
        return form;
    }
}
