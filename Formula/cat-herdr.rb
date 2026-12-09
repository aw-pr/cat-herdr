class CatHerdr < Formula
  include Language::Python::Virtualenv

  desc "Terminal dashboard for Claude Code and Codex agents in tmux"
  homepage "https://github.com/aw-pr/cat-herdr"
  # Homebrew reads the copy in the aw-pr/homebrew-cat-herdr tap, so change
  # that one first.
  url "https://github.com/aw-pr/cat-herdr/releases/download/v0.1.0/cat_herdr-0.1.0.tar.gz"
  sha256 "bcd31894fd5eba5ad2db2f4165aa69f4b18b333abca5fdf7d5dfcabfe4d890ad"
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
