//! `iris-scenarios`: run and record the relay scenarios. See `iris_scenarios::cli`.

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(iris_scenarios::cli::main(&args));
}
