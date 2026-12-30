#![forbid(unsafe_code)]

pub mod lexical;

#[cfg(feature = "python")]
#[pyo3::pymodule]
mod ling_native {
    use super::lexical;
    use pyo3::prelude::*;
    use pyo3::pybacked::PyBackedStr;

    #[pyfunction]
    fn term_postings(
        py: Python<'_>,
        terms: Vec<PyBackedStr>,
        documents: Vec<PyBackedStr>,
    ) -> (Vec<usize>, Vec<Vec<usize>>) {
        py.detach(|| lexical::term_postings(&terms, &documents))
    }
}
