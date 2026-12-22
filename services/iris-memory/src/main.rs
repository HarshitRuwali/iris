use iris_core::paths::Env;
use std::io;

fn main() {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    let code = iris_memory::cli::run(&args, &Env::process(), &mut io::stdout().lock());
    std::process::exit(code);
}
