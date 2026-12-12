using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;
using System.Linq;

static class DesktopLauncher {
    [STAThread]
    public static int Main(string[] args) {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        var headless = args.Contains("--no-window") || args.Contains("--daemon");
        try {
            string file = Path.Combine(dir, @"app\desktop_entry.py");
            var start = new ProcessStartInfo(Path.Combine(dir, @"runtime\python.exe"));
            start.WorkingDirectory = Path.Combine(dir, "app");
            start.CreateNoWindow = true;
            start.UseShellExecute = false;
            start.Arguments = "-B -s -E -X utf8 \"" + file + "\"" + (headless ? " --no-window" : "") +
                (args.Contains("--lan") ? " --lan" : "");
            start.EnvironmentVariables.Remove("PYTHONHOME");
            start.EnvironmentVariables.Remove("PYTHONPATH");
            start.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            start.EnvironmentVariables["PYTHONUTF8"] = "1";
            start.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";
            using(var p = Process.Start(start)) {
                p.WaitForExit();
                return p.ExitCode;
            }
        } catch(Exception ex) {
            if (!headless) MessageBox.Show("请先完整解压软件目录。\n" + ex.Message,"多端协同台");
            return 1;
        }
    }
}
