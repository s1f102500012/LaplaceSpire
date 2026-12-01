namespace OfflineSearchHarness;

/// <summary>
/// 锁步对拍宿主入口。上游 Program.Main 仍编译进来但不作入口（见 csproj 的 StartupObject）。
/// </summary>
internal static class LockstepProgram
{
    private const string Usage = """
        用法:
          dotnet OfflineSearchHarness.dll --lockstep [--fights N] [--seed S] [--phase all|sweep|synergy|high-risk]
                                          [--max-turns T] [--out DIR] [--sts2 PATH] [--ignore-file PATH]
                                          [--mode capture|diff] [--export-roots DIR] [--max-repro-per-class N]
                                          [--anchor step|turn|fight] [--chain replay|reimport] [--step-cmd step-host|step] [--save-states DIR]
                                          [--fight-start K] [--fight-count M] [--targeted FILE] [--coverage-out FILE]
                                          [--guide-prior FILE] [--guide-upgrade]
          dotnet OfflineSearchHarness.dll --export-gatekeeper [--fights N] [--seed S] [--phase P] [--fight-start K] [--fight-count M]
                                          [--max-turns T] [--budget-s T] [--dop N] --out DIR
          dotnet OfflineSearchHarness.dll --upstream-fuzz <上游 --fuzz-combat 的参数...>
          dotnet OfflineSearchHarness.dll --versus --sts2 PATH [--budget-s T] [--dop N] [--fights N] [--seed S] [--phase P]
                                          [--max-turns T] [--configs cs,rust-prod,rust-best] [--best-beam W] [--best-nodes N]
                                          [--only-fight I] [--bundles DIR [--only TAG,...] | --specs LIST] [--force-theft] [--out DIR]
          dotnet OfflineSearchHarness.dll --timed-versus --sts2 PATH (--bundles DIR [--only TAG,...] | --gatekeeper LIST)
                                          [--budgets-ms 500,3000,30000] [--repeats 3] [--dop 4] [--configs cs,rust-single,rust-refine[,rust-host]]
                                          [--refine-turns 3] [--main-share 0.5] [--grace-ms N] [--warmup 2] [--policy-dir DIR] [--out DIR]
          dotnet OfflineSearchHarness.dll --replay-routes --routes FILE --bundles DIR --sts2 PATH [--ignore-file PATH]
                                          [--only NAME,...] [--sources LABEL,...] [--max-steps N] [--out DIR]
          dotnet OfflineSearchHarness.dll --replay-scenario-routes --routes FILE --sts2 PATH [--ignore-file PATH]
                                          [--only NAME,...] [--sources LABEL,...] [--max-steps N] [--out DIR]
          dotnet OfflineSearchHarness.dll --restore-bundle <包目录|含多个包目录的目录>... [--out DIR] [--only TAG,...]
                                          [--no-fix] [--no-stage2] [--budget-s T] [--dop N]

          --lockstep       真游戏为锚、Rust 内核旁路的锁步对拍（见 tools/lockstep-host/README.md）
          --versus         C# 求解器 vs Rust 求解器（同一批真游戏根、同一时间预算，C# HotKernel 当裁判）
          --timed-versus   同时间对比：同一真实根、同墙钟预算与线程数，C# 与 Rust（单次 / 含重解）各跑若干次，同一裁判按 v2 打分
          --replay-routes  把 Rust 路线放回恢复出的原局（真游戏）逐步回放，Rust 连走同一路线，逐步比状态、最后比结局
          --replay-scenario-routes 同 --replay-routes，但真游戏一侧重建 --versus 的随机场景 / 规格场景
          --restore-bundle 把已解开的社区对局包恢复成原局第 1 回合（含牌序与洗牌流），导出根状态与宿主请求
          --export-gatekeeper 同 --lockstep 的场景生成，只开战到第 1 回合，导出根状态与宿主请求（守门语料）
          --upstream-fuzz  原样调用上游 CombatDiffFuzzer.RunFuzz（真游戏 vs C# HotKernel），用于验证接线
        """;

    private static int Main(string[] args)
    {
        if (args.Length == 0 || args[0] is "-h" or "--help")
        {
            Console.WriteLine(Usage);
            return args.Length == 0 ? 2 : 0;
        }
        return args[0] switch
        {
            "--upstream-fuzz" => CombatDiffFuzzer.RunFuzz(args.Skip(1).ToArray()),
            "--lockstep" => RustLockstepFuzzer.Run(args.Skip(1).ToArray()),
            "--versus" => VersusRunner.Run(args.Skip(1).ToArray()),
            "--timed-versus" => TimedVersusRunner.Run(args.Skip(1).ToArray()),
            "--replay-routes" => RustLockstepFuzzer.RunReplayRoutes(args.Skip(1).ToArray()),
            "--replay-scenario-routes" => RustLockstepFuzzer.RunReplayScenarioRoutes(args.Skip(1).ToArray()),
            "--restore-bundle" => RestoreRunner.Run(args.Skip(1).ToArray()),
            "--export-gatekeeper" => GatekeeperExporter.Run(args.Skip(1).ToArray()),
            _ => Fail($"未知参数 {args[0]}"),
        };
    }

    private static int Fail(string msg)
    {
        Console.Error.WriteLine(msg);
        Console.Error.WriteLine(Usage);
        return 2;
    }
}
