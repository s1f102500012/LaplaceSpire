# LaplaceSpire 采数据镜像：Rust 工具链（钉 1.96.0，与 macOS 参考机相同）+ .NET 9 SDK，构建 Rust 库，外壳在容器启动时构建。
#
# 构建上下文是运行包的 src/（公开源码，make_bundle.sh 生成；含 .cargo-offline/ 与 .nuget-local/，构建不连网）：
#   docker build --network none -t laplace-collect -f <运行包>/src/tools/cloud/Dockerfile <运行包>/src
# !!! 游戏与模组程序集（运行包的 private/）绝不 COPY 进镜像、不进构建上下文；运行时只读挂载到 /private。
#     这个镜像也不要推送到任何公开仓库（里面虽没有游戏文件，但没有必要公开）。
FROM mcr.microsoft.com/dotnet/sdk:9.0 AS dotnet

FROM rust:1.96.0-bookworm
COPY --from=dotnet /usr/share/dotnet /usr/share/dotnet
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet
ENV DOTNET_ROOT=/usr/share/dotnet DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1 \
    DOTNET_SKIP_FIRST_TIME_EXPERIENCE=1 DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=1
WORKDIR /work/repo
COPY . /work/repo
RUN test ! -e private && test ! -e upstream/CombatSolver/.godot
ARG CARGO_JOBS=3
RUN if [ -d .cargo-offline ]; then cp -a .cargo-offline/registry "$CARGO_HOME/"; off=--offline; else off=""; fi; \
    cargo build --release --locked $off -j ${CARGO_JOBS} -p sts2-ffi -p sts2-cli
RUN if [ -d .nuget-local ]; then src="--source /work/repo/.nuget-local"; else src=""; fi; \
    dotnet restore tools/laplace-host/LaplaceHost.csproj $src
ENTRYPOINT ["/work/repo/tools/cloud/container_entry.sh"]
