from taiga.mdrender.service import render_and_extract


def test_underline_survives_markdown_rendering():
    rendered, _ = render_and_extract(None, 'Before <u>underlined</u> after.')
    assert '<u>underlined</u>' in rendered


def test_underline_combines_with_other_formatting():
    rendered, _ = render_and_extract(None, '<p><u><strong>Bold</strong> and <em>italic</em></u></p>\n\n- <u>List item</u>\n\n<a href="https://example.com"><u>Link</u></a>')
    assert '<u><strong>Bold</strong> and <em>italic</em></u>' in rendered
    assert '<li><u>List item</u></li>' in rendered
    assert '<u>Link</u></a>' in rendered


def test_underline_does_not_allow_unsafe_attributes_or_tags():
    rendered, _ = render_and_extract(None, '<u onclick="alert(1)">Text</u><script>alert(1)</script>')
    assert '<u>Text</u>' in rendered
    assert 'onclick=' not in rendered
    assert '<script>' not in rendered
