using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Windows.Forms;

internal static class GlassTheme
{
    internal static readonly Color Ink = Color.FromArgb(22, 42, 63);
    internal static readonly Color Muted = Color.FromArgb(65, 87, 108);
    internal static readonly Color Surface = Color.FromArgb(225, 239, 252);
    internal static readonly Color Accent = Color.FromArgb(26, 76, 140);

    internal static Panel CreateToolbar()
    {
        return new ToolbarPanel { BackColor = Surface };
    }

    internal static void ConfigureButton(Button button, GlassButtonStyle style)
    {
        var glassButton = (GlassButton)button;
        glassButton.Appearance = style;
        glassButton.Cursor = style == GlassButtonStyle.Selected || !glassButton.Enabled
            ? Cursors.Default
            : Cursors.Hand;
        glassButton.Invalidate();
    }

    private sealed class ToolbarPanel : Panel
    {
        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            using (var border = new Pen(Color.FromArgb(198, 215, 235)))
                e.Graphics.DrawLine(border, 0, Height - 1, Width, Height - 1);
        }
    }
}

internal enum GlassButtonStyle
{
    Secondary,
    Primary,
    Tab,
    Selected,
    Ready
}

internal sealed class GlassButton : Button
{
    private bool hovered;
    internal GlassButtonStyle Appearance { get; set; }

    internal GlassButton()
    {
        SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint, true);
        BackColor = GlassTheme.Surface;
        ForeColor = GlassTheme.Ink;
        FlatStyle = FlatStyle.Flat;
        FlatAppearance.BorderSize = 0;
        UseVisualStyleBackColor = false;
        Font = new Font("Segoe UI", 9.5F, FontStyle.Regular, GraphicsUnit.Point);
    }

    protected override void OnMouseEnter(EventArgs e)
    {
        base.OnMouseEnter(e);
        hovered = true;
        Invalidate();
    }

    protected override void OnMouseLeave(EventArgs e)
    {
        base.OnMouseLeave(e);
        hovered = false;
        Invalidate();
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        if (SystemInformation.HighContrast)
        {
            base.OnPaint(e);
            return;
        }

        e.Graphics.Clear(BackColor);
        bool primary = Appearance == GlassButtonStyle.Primary && Enabled;
        bool selected = Appearance == GlassButtonStyle.Selected;
        bool hover = hovered && Enabled;
        Color fill = Color.FromArgb(188, 255, 255, 255);
        Color border = Color.FromArgb(175, 195, 218);
        Color text = GlassTheme.Ink;
        if (selected)
        {
            fill = Color.FromArgb(212, 230, 252);
            border = Color.FromArgb(156, 191, 233);
            text = GlassTheme.Accent;
        }
        else if (primary)
        {
            fill = hover ? Color.FromArgb(30, 91, 166) : GlassTheme.Accent;
            border = GlassTheme.Accent;
            text = Color.White;
        }
        else if (Appearance == GlassButtonStyle.Ready)
        {
            fill = Color.FromArgb(216, 239, 231);
            border = Color.FromArgb(171, 211, 196);
            text = Color.FromArgb(33, 93, 75);
        }
        else if (!Enabled)
        {
            fill = Color.FromArgb(226, 235, 245);
            border = Color.FromArgb(185, 204, 224);
            text = GlassTheme.Muted;
        }
        else if (Appearance == GlassButtonStyle.Tab && !hover)
        {
            fill = BackColor;
            border = BackColor;
        }
        else if (hover)
        {
            fill = Color.White;
            border = Color.FromArgb(147, 176, 210);
        }

        float diameter = 18F * e.Graphics.DpiX / 96F;
        float right = Width - 1.5F;
        float bottom = Height - 1.5F;
        if (right > diameter && bottom > diameter)
        {
            using (var shape = new GraphicsPath())
            {
                shape.AddArc(.5F, .5F, diameter, diameter, 180, 90);
                shape.AddArc(right - diameter, .5F, diameter, diameter, 270, 90);
                shape.AddArc(right - diameter, bottom - diameter, diameter, diameter, 0, 90);
                shape.AddArc(.5F, bottom - diameter, diameter, diameter, 90, 90);
                shape.CloseFigure();
                e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
                using (var brush = new SolidBrush(fill)) e.Graphics.FillPath(brush, shape);
                using (var pen = new Pen(border)) e.Graphics.DrawPath(pen, shape);
            }
        }
        TextRenderer.DrawText(e.Graphics, Text, Font, ClientRectangle, text,
            TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter | TextFormatFlags.SingleLine);
        if (Focused && ShowFocusCues)
            ControlPaint.DrawFocusRectangle(e.Graphics, Rectangle.Inflate(ClientRectangle, -4, -4));
    }
}
