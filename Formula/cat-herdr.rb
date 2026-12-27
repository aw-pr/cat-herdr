class CatHerdr < Formula
  include Language::Python::Virtualenv

  desc "Terminal dashboard for Claude Code and Codex agents in tmux"
  homepage "https://github.com/aw-pr/cat-herdr"
  # Homebrew reads the copy in the aw-pr/homebrew-cat-herdr tap, so change
  # that one first.
  url "https://github.com/aw-pr/cat-herdr/releases/download/v0.4.0/cat_herdr-0.4.0.tar.gz"
  sha256 "d1344a2cc20d470ef35ff78af7299eaa8f9449af8b86ba9bdd34605c79d5e786"
  license "MIT"

  depends_on "python@3.12"
  depends_on "tmux"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match "Cat Herdr", shell_output("#{bin}/cat-herdr --help")
    assert_match version.to_s, shell_output("#{bin}/cat-herdr --version")
  end
end
