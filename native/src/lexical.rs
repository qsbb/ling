//! Temporary inverted index over a single, already visible batch of texts.

use std::collections::{HashMap, HashSet};

/// Return distinct term counts per document and document positions per query term.
/// The caller supplies distinct terms. No document IDs or cross-request state.
pub fn term_postings<S: AsRef<str>>(terms: &[S], documents: &[S]) -> (Vec<usize>, Vec<Vec<usize>>) {
    let wanted: HashMap<_, _> = terms
        .iter()
        .enumerate()
        .map(|(i, term)| (term.as_ref().as_bytes(), i))
        .collect();
    let mut lengths = Vec::with_capacity(documents.len());
    let mut postings = vec![Vec::new(); terms.len()];
    for (position, document) in documents.iter().enumerate() {
        let text = document.as_ref().to_lowercase();
        let words = text
            .as_bytes()
            .split(|b| !b.is_ascii_alphanumeric() && *b != b'_')
            .filter(|word| word.len() >= 2);

        // Ling joins Han characters across separators before taking bigrams.
        // Every scalar in this exact range occupies three UTF-8 bytes.
        let han: String = text
            .chars()
            .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
            .collect();
        let mut unique: HashSet<&[u8]> = words.collect();
        if han.len() == 3 {
            unique.insert(han.as_bytes());
        } else {
            unique.extend(han.as_bytes().windows(6).step_by(3));
        }
        lengths.push(unique.len());
        for term in unique {
            if let Some(&index) = wanted.get(term) {
                postings[index].push(position);
            }
        }
    }
    (lengths, postings)
}

#[cfg(test)]
mod tests {
    use super::term_postings as index;

    #[test]
    fn distinct_terms_and_positions_include_non_matching_documents() {
        let (lengths, postings) = index(
            &["蓝鲸", "sea_2", "猫", "x", "missing"],
            &["蓝 SEA_2 🐋 鲸 sea_2", "", "猫 x", "蓝鲸蓝鲸", "other"],
        );
        assert_eq!(lengths, [2, 0, 1, 2, 1]);
        assert_eq!(postings, [vec![0, 3], vec![0], vec![2], vec![], vec![]]);
    }

    #[test]
    fn unicode_lowercase_and_exact_han_range() {
        let (lengths, postings) = index(
            &["ok", "一\u{9fff}", "字"],
            &["OK", "\u{4dff}一\u{9fff}\u{a000}", "字㐀", "1 --- _"],
        );
        assert_eq!(lengths, [1, 1, 1, 0]);
        assert_eq!(postings, [vec![0], vec![1], vec![2]]);
    }

    #[test]
    fn empty_inputs_do_not_invent_matches() {
        assert_eq!(index(&["猫"], &[]), (vec![], vec![vec![]]));
        assert_eq!(index(&[], &["猫", "cat"]), (vec![1, 1], vec![]));
    }
}
