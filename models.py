from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from app import db

# --- Tabela de Associação para Similares (Many-to-Many) ---
similares_association = db.Table(
    "similares_association",
    db.Column("produto_id", db.Integer, db.ForeignKey("produto.id"), primary_key=True),
    db.Column("similar_id", db.Integer, db.ForeignKey("produto.id"), primary_key=True),
)


# --- Modelos de Dados ---
class Produto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    codigo = db.Column(db.String(50), nullable=False, index=True)
    grupo = db.Column(db.String(50), nullable=True, index=True)
    fornecedor = db.Column(db.String(100), nullable=True, index=True)
    conversoes = db.Column(db.Text, nullable=True)
    medidas = db.Column(db.String(255), nullable=True)
    observacoes = db.Column(db.Text, nullable=True)
    preco_loja = db.Column(db.Float, nullable=True, default=0.0)
    ativo_loja = db.Column(db.Boolean, nullable=False, default=False)
    estoque_loja = db.Column(db.Integer, nullable=False, default=0)
    descricao_loja = db.Column(db.Text, nullable=True)
    mercado_livre_url = db.Column(db.String(255), nullable=True)

    similares = db.relationship(
        "Produto",
        secondary=similares_association,
        primaryjoin=(similares_association.c.produto_id == id),
        secondaryjoin=(similares_association.c.similar_id == id),
        backref=db.backref("similar_to"),
    )

    aplicacoes = db.relationship(
        "Aplicacao", backref="produto", lazy="joined", cascade="all, delete-orphan"
    )
    imagens = db.relationship(
        "ImagemProduto",
        backref="produto",
        lazy="joined",
        cascade="all, delete-orphan",
        order_by="ImagemProduto.ordem",
    )

    __table_args__ = (
        db.UniqueConstraint("codigo", "fornecedor", name="uq_codigo_fornecedor"),
    )

    def __repr__(self):
        return f"<Produto {self.nome}>"


class Aplicacao(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"), nullable=False)
    veiculo = db.Column(db.String(100), nullable=True)
    ano = db.Column(db.String(10), nullable=True)
    motor = db.Column(db.String(100), nullable=True)
    conf_mtr = db.Column(db.String(100), nullable=True)
    montadora = db.Column(db.String(100), nullable=True)

    def __repr__(self):
        return f"<Aplicacao {self.montadora} {self.veiculo}>"


class ImagemProduto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"), nullable=False)
    filename = db.Column(db.String(100), nullable=False)
    ordem = db.Column(db.Integer, default=0)

    def __repr__(self):
        return f"<ImagemProduto {self.filename}>"


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    password_hash = db.Column(db.String(150), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class SugestaoIgnorada(db.Model):
    """Guarda sugestões ignoradas pelo usuário/administrador por produto.

    Cada linha representa que, para o produto principal `produto_id`, a sugestão
    `sugestao_id` foi marcada como ignorada — assim não será mostrada novamente
    nas sugestões automáticas.
    """
    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey("produto.id"), nullable=False)
    sugestao_id = db.Column(db.Integer, db.ForeignKey("produto.id"), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("produto_id", "sugestao_id", name="uq_ignorar_sugestao"),
    )


class Contato(db.Model):
    """Model para gerenciar contatos com integração WhatsApp"""
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(150), nullable=False)
    empresa = db.Column(db.String(200), nullable=True)
    telefone = db.Column(db.String(20), nullable=True)
    whatsapp = db.Column(db.String(20), nullable=True)
    email = db.Column(db.String(150), nullable=True)
    cargo = db.Column(db.String(100), nullable=True)
    endereco = db.Column(db.Text, nullable=True)
    observacoes = db.Column(db.Text, nullable=True)
    favorito = db.Column(db.Boolean, default=False)
    data_criacao = db.Column(db.DateTime, default=db.func.current_timestamp())
    data_atualizacao = db.Column(db.DateTime, default=db.func.current_timestamp(), onupdate=db.func.current_timestamp())

    def __repr__(self):
        return f"<Contato {self.nome}>"

    @property
    def whatsapp_formatado(self):
        """Retorna o WhatsApp formatado para links diretos"""
        if not self.whatsapp:
            return None
        # Remove caracteres não numéricos
        numero = ''.join(filter(str.isdigit, self.whatsapp))
        # Se não começar com 55, adiciona o código do Brasil
        if not numero.startswith('55') and len(numero) >= 10:
            numero = '55' + numero
        return numero
