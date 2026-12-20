class CatHerdr < Formula
  include Language::Python::Virtualenv

  desc "Terminal dashboard for Claude Code and Codex agents in tmux"
  homepage "https://github.com/aw-pr/cat-herdr"
  # Homebrew reads the copy in the aw-pr/homebrew-cat-herdr tap, so change
  # that one first.
  url "https://github.com/aw-pr/cat-herdr/releases/download/v0.3.0/cat_herdr-0.3.0.tar.gz"
  sha256 "89c1c74fef7cdeac5296a584485f9329b7e57c41db9fa7ae9b561b85d48b0ec1"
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
