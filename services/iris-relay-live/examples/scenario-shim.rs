//! The program the scenario sandbox's stand-in commands run, for this crate's tests: a test cannot
//! name another crate's binary, but cargo builds the examples of its own crate beside it.

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(iris_scenarios::cli::main(&args));
}
