import zipfile, os, torch, torch.nn as nn
import pandas as pd
import numpy as np
from sklearn.model_selection import train_test_split
from sklearn.metrics import recall_score, precision_score, f1_score, accuracy_score, confusion_matrix
from torch.nn.utils.rnn import pack_padded_sequence, pad_packed_sequence
from torch.utils.data import Dataset, DataLoader

zip_path = r'kaggle_notebooks\Repro_Paper2_EdgeAI_WBCE_and_ExplainableDetector_Deliverables\Repro_Paper2_EdgeAI_WBCE_and_ExplainableDetector_UCI5574\sms_spam.zip'
with zipfile.ZipFile(zip_path, 'r') as z:
    with z.open('SMSSpamCollection') as f:
        df = pd.read_csv(f, sep='\t', names=['label_str', 'text'], header=None)

df = df.dropna(subset=['text']).reset_index(drop=True)
df['label'] = (df['label_str'].str.strip().str.lower() == 'spam').astype(int)

# Exact 965 ham / 150 spam split
ham_df = df[df['label'] == 0]
spam_df = df[df['label'] == 1]
ham_train, ham_test = train_test_split(ham_df, test_size=965, random_state=42)
spam_train, spam_test = train_test_split(spam_df, test_size=150, random_state=42)

test_df = pd.concat([ham_test, spam_test]).sample(frac=1.0, random_state=42).reset_index(drop=True)
train_df = pd.concat([ham_train, spam_train]).sample(frac=1.0, random_state=42).reset_index(drop=True)

print("Train:", len(train_df), "Test:", len(test_df))
print("Test Ham:", (test_df['label'] == 0).sum(), "Test Spam:", (test_df['label'] == 1).sum())

# Vocab
word_counts = {}
for text in train_df['text']:
    for token in str(text).lower().split():
        word_counts[token] = word_counts.get(token, 0) + 1

VOCAB_SIZE = 15000
sorted_vocab = sorted(word_counts.items(), key=lambda x: x[1], reverse=True)[:VOCAB_SIZE - 2]
vocab = {'<PAD>': 0, '<UNK>': 1}
for word, _ in sorted_vocab:
    vocab[word] = len(vocab)

def text_pipeline(text, max_len=100):
    tokens = [vocab.get(w, 1) for w in str(text).lower().split()][:max_len]
    length = max(len(tokens), 1)
    padded = tokens + [0] * (max_len - len(tokens))
    return padded, length

class SMSDataset(Dataset):
    def __init__(self, frame):
        self.samples = [text_pipeline(t) for t in frame['text']]
        self.labels = frame['label'].values.astype(np.float32)
    def __len__(self): return len(self.labels)
    def __getitem__(self, idx):
        padded, length = self.samples[idx]
        return torch.tensor(padded, dtype=torch.long), torch.tensor(length, dtype=torch.long), torch.tensor(self.labels[idx], dtype=torch.float)

train_loader = DataLoader(SMSDataset(train_df), batch_size=64, shuffle=True)
test_loader = DataLoader(SMSDataset(test_df), batch_size=64, shuffle=False)

class CostSensitiveBiGRU(nn.Module):
    def __init__(self, vocab_sz=15000, embed_dim=128, hidden_dim=128):
        super().__init__()
        self.embedding = nn.Embedding(vocab_sz, embed_dim, padding_idx=0)
        self.gru = nn.GRU(embed_dim, hidden_dim, batch_first=True, bidirectional=True)
        self.fc = nn.Linear(hidden_dim * 4, 1)

    def forward(self, input_ids, lengths):
        emb = self.embedding(input_ids)
        packed = pack_padded_sequence(emb, lengths.cpu(), batch_first=True, enforce_sorted=False)
        packed_out, _ = self.gru(packed)
        out, _ = pad_packed_sequence(packed_out, batch_first=True, total_length=input_ids.size(1))
        mask = (input_ids != 0).unsqueeze(-1)
        out_masked_for_max = out.masked_fill(~mask, -1e9)
        max_pool = torch.max(out_masked_for_max, dim=1)[0]
        out_masked_for_avg = out.masked_fill(~mask, 0.0)
        lens = lengths.unsqueeze(1).float().clamp(min=1.0)
        avg_pool = torch.sum(out_masked_for_avg, dim=1) / lens
        pooled = torch.cat([max_pool, avg_pool], dim=1)
        return self.fc(pooled).squeeze(-1)

device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
print('Device:', device)

# Train Standard BCE vs WBCE
for mode, weight in [("BCE", 1.0), ("WBCE", 6.46)]:
    torch.manual_seed(42)
    np.random.seed(42)
    model = CostSensitiveBiGRU(embed_dim=128, hidden_dim=128).to(device)
    pos_w = torch.tensor([weight], device=device)
    criterion = nn.BCEWithLogitsLoss(pos_weight=pos_w)
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3, weight_decay=1e-4)

    for epoch in range(1, 16):
        model.train()
        for ids, lens, labels in train_loader:
            ids, lens, labels = ids.to(device), lens.to(device), labels.to(device)
            optimizer.zero_grad()
            loss = criterion(model(ids, lens), labels)
            loss.backward()
            optimizer.step()

    model.eval()
    all_probs, all_labels = [], []
    with torch.no_grad():
        for ids, lens, labels in test_loader:
            ids, lens = ids.to(device), lens.to(device)
            probs = torch.sigmoid(model(ids, lens))
            all_probs.extend(probs.cpu().numpy())
            all_labels.extend(labels.numpy())

    all_labels = np.array(all_labels)
    all_probs = np.array(all_probs)
    preds = (all_probs >= 0.5).astype(int)
    rec = recall_score(all_labels, preds) * 100
    acc = accuracy_score(all_labels, preds) * 100
    f1 = f1_score(all_labels, preds) * 100
    tn, fp, fn, tp = confusion_matrix(all_labels, preds).ravel()
    print(f"[{mode}] Recall={rec:.2f}%, Acc={acc:.2f}%, F1={f1:.2f}%, TN={tn}, FP={fp}, FN={fn}, TP={tp}")
