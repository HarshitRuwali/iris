use std::process::ExitCode;

fn main() -> ExitCode {
    ExitCode::from(iris_judge::cli::run_process())
}
