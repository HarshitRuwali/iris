use iris_core::paths::Env;

fn main() {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let code = iris_notify::cli::run(&args, &Env::process(), &mut std::io::stdout().lock());
    std::process::exit(code);
}
